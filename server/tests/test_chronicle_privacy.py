"""Unit & integration tests for Chronicle read-only memory providers and fail-closed group privacy."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from juus_server.app import create_app
from juus_server.config import Settings
from juus_server.memory import (
    ChronicleFileMemoryProvider,
    ChronicleHttpMemoryProvider,
)
from juus_server.privacy import (
    MemoryItem,
    filter_memories_for_context,
    format_memory_prompt_note,
)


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


class RecordingGateway:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def complete(
        self,
        *,
        messages: Any,
        metadata: Mapping[str, str] | None = None,
        max_tokens: int | None = None,
        model: str | None = None,
    ) -> str:
        self.calls.append({"messages": list(messages), "metadata": dict(metadata or {})})
        return "<bubble>明白，聊点轻松的。</bubble>"

    async def aclose(self) -> None:
        return None


class StaticMemoryProvider:
    configured = True

    def __init__(self, items: Sequence[MemoryItem]) -> None:
        self._items = tuple(items)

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
        return self._items[:limit]

    async def aclose(self) -> None:
        return None


def test_group_privacy_gate_is_fail_closed_and_blocks_all_sensitive_domains() -> None:
    items = [
        # Safe allowlisted items
        MemoryItem(id="m1", content="指挥官喜欢被叫作小安", category="name", source="chronicle"),
        MemoryItem(id="m2", content="爱喝冰美式，不太吃香菜", category="taste", source="chronicle"),
        MemoryItem(
            id="m3", content="周末喜欢听爵士乐和拼模型", category="hobby", source="direct_chat"
        ),
        MemoryItem(
            id="m4",
            content="上周在港区茶话会约好一起办红茶品鉴",
            category="group_shared",
            source="group_chat",
            conversation_id="grp:tea",
        ),
        # Cross-group leak attempt
        MemoryItem(
            id="m5",
            content="另一个小群里约了周五通宵",
            category="group_shared",
            source="group_chat",
            conversation_id="grp:other",
        ),
        # Sensitive categories from DM / Chronicle
        MemoryItem(
            id="m6", content="最近失眠胃痛去医院挂号了", category="health", source="direct_chat"
        ),
        MemoryItem(
            id="m7", content="这个月房贷和信用卡账单压力大", category="finance", source="chronicle"
        ),
        MemoryItem(
            id="m8",
            content="老板天天逼着加班还被同事甩锅",
            category="work_stress",
            source="direct_chat",
        ),
        MemoryItem(
            id="m9",
            content="私下说别告诉别人，昨晚有点崩溃",
            category="private_vent",
            source="direct_chat",
        ),
        MemoryItem(
            id="m10",
            content="家庭地址在虚构海滨小区 8 栋 3 单元",
            category="address",
            source="chronicle",
        ),
        MemoryItem(
            id="m11",
            content="备用密码是 mock_test_secret_pass_99",
            category="secret",
            source="direct_chat",
        ),
        # Uncategorized / unknown category -> MUST fail closed in group!
        MemoryItem(
            id="m12", content="随手记的一条未分类备忘", category="unknown", source="chronicle"
        ),
        # Defense-in-depth: mislabelled as safe 'hobby'/'taste' but contains sensitive text!
        MemoryItem(
            id="m13", content="爱喝咖啡但吃药期间医生不让喝", category="taste", source="direct_chat"
        ),
        MemoryItem(
            id="m14", content="周末研究股票亏了不少工资", category="hobby", source="chronicle"
        ),
        MemoryItem(
            id="m15",
            content="住址在 742 Evergreen Terrace Ave",
            category="hobby",
            source="chronicle",
        ),
        MemoryItem(
            id="m16",
            content="我的 api_key 是 mock_test_secret_key_xyz",
            category="name",
            source="chronicle",
        ),
    ]

    result = filter_memories_for_context(
        items,
        conversation_kind="group",
        conversation_id="grp:tea",
    )
    allowed_ids = [item.id for item in result.allowed]
    blocked_by_id = {item.item_id: item.reason for item in result.blocked}

    assert allowed_ids == ["m1", "m2", "m3", "m4"]
    assert blocked_by_id["m5"] == "cross_group_boundary"
    assert blocked_by_id["m6"].startswith("category_not_allowlisted")
    assert blocked_by_id["m7"].startswith("category_not_allowlisted")
    assert blocked_by_id["m8"].startswith("category_not_allowlisted")
    assert blocked_by_id["m9"].startswith("category_not_allowlisted")
    assert blocked_by_id["m10"].startswith("category_not_allowlisted")
    assert blocked_by_id["m11"].startswith("category_not_allowlisted")
    assert blocked_by_id["m12"] == "category_not_allowlisted:unknown"
    assert "health" in blocked_by_id["m13"]
    assert "finance" in blocked_by_id["m14"]
    assert "address_pii" in blocked_by_id["m15"]
    assert "secret" in blocked_by_id["m16"]

    note = format_memory_prompt_note(result.allowed, is_group=True)
    assert note is not None
    assert "冰美式" in note
    assert "红茶品鉴" in note
    assert "失眠" not in note
    assert "房贷" not in note
    assert "加班" not in note
    assert "崩溃" not in note
    assert "虚构海滨小区" not in note
    assert "mock_test_secret" not in note
    assert "另一个小群" not in note


def test_direct_chat_allows_non_secret_chronicle_context_but_strips_secrets() -> None:
    items = [
        MemoryItem(
            id="d1", content="最近工作压力大，有点失眠", category="health", source="chronicle"
        ),
        MemoryItem(id="d2", content="爱喝冰美式", category="taste", source="chronicle"),
        MemoryItem(
            id="d3",
            content="登录令牌 Bearer mock_test_secret_token_abc",
            category="work_stress",
            source="chronicle",
        ),
        MemoryItem(
            id="d4",
            content="只属于企业单聊的私密记录",
            category="private_vent",
            source="direct_chat",
            conversation_id="dm:enterprise",
        ),
    ]
    result = filter_memories_for_context(
        items,
        conversation_kind="direct",
        conversation_id="dm:belfast",
    )
    assert [item.id for item in result.allowed] == ["d1", "d2"]
    blocked = {b.item_id: b.reason for b in result.blocked}
    assert blocked["d3"] == "secret_stripped"
    assert blocked["d4"] == "other_conversation_scoped"


def test_chronicle_http_and_file_providers_read_and_degrade_cleanly(tmp_path: Path) -> None:
    seen_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("authorization", ""))
        if request.url.path == "/fail":
            return httpx.Response(503, text="unavailable")
        return httpx.Response(
            200,
            json={
                "items": [
                    {"id": "c1", "content": "喜欢红茶和轻音乐", "category": "hobby"},
                    {"id": "c2", "content": "最近体检血压偏高", "category": "health"},
                ]
            },
        )

    async def scenario() -> None:
        http_provider = ChronicleHttpMemoryProvider(
            api_url="https://chronicle.example.invalid/api/v1/summary",
            api_token="mock_test_secret_chronicle_tok",
            transport=httpx.MockTransport(handler),
        )
        items = await http_provider.fetch_recent_memories(
            conversation_id="dm:belfast",
            conversation_kind="direct",
            character_id="belfast",
            query="茶",
        )
        assert len(items) == 2
        assert items[0].content == "喜欢红茶和轻音乐"
        assert seen_headers[0] == "Bearer mock_test_secret_chronicle_tok"
        await http_provider.aclose()

        failing = ChronicleHttpMemoryProvider(
            api_url="https://chronicle.example.invalid/fail",
            transport=httpx.MockTransport(handler),
        )
        assert (
            await failing.fetch_recent_memories(
                conversation_id="dm:belfast",
                conversation_kind="direct",
                character_id="belfast",
            )
            == ()
        )
        await failing.aclose()

        # Local JSONL summary file via configurable path (no hardcoded private paths)
        jsonl_path = tmp_path / "chronicle.jsonl"
        jsonl_path.write_text(
            "\n".join(
                [
                    json.dumps(
                        {"id": "f1", "summary": "喜欢热乌龙茶", "category": "taste"},
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {"id": "f2", "summary": "房贷下周扣款", "category": "finance"},
                        ensure_ascii=False,
                    ),
                ]
            ),
            encoding="utf-8",
        )
        file_provider = ChronicleFileMemoryProvider(summary_file=jsonl_path)
        file_items = await file_provider.fetch_recent_memories(
            conversation_id="dm:belfast",
            conversation_kind="direct",
            character_id="belfast",
        )
        assert [i.id for i in file_items] == ["f1", "f2"]

        missing_provider = ChronicleFileMemoryProvider(summary_file=tmp_path / "missing.json")
        assert (
            await missing_provider.fetch_recent_memories(
                conversation_id="dm:belfast",
                conversation_kind="direct",
                character_id="belfast",
            )
            == ()
        )

    asyncio.run(scenario())


def test_chat_engine_injects_filtered_memories_without_leaking_dm_secrets_to_group(
    tmp_path: Path,
) -> None:
    gateway = RecordingGateway()
    provider = StaticMemoryProvider(
        [
            MemoryItem(
                id="pub-taste", content="最爱喝加冰乌龙茶", category="taste", source="chronicle"
            ),
            MemoryItem(
                id="pub-hobby", content="最近在追古典室内乐", category="hobby", source="chronicle"
            ),
            MemoryItem(
                id="priv-health",
                content="昨天失眠去医院开了安眠药",
                category="health",
                source="direct_chat",
            ),
            MemoryItem(
                id="priv-finance",
                content="年薪和银行卡余额不想让别人知道",
                category="finance",
                source="direct_chat",
            ),
            MemoryItem(
                id="priv-work",
                content="对上司临时加班非常火大",
                category="work_stress",
                source="direct_chat",
            ),
            MemoryItem(
                id="priv-secret",
                content="私钥口令 mock_test_secret_vault_00",
                category="secret",
                source="direct_chat",
            ),
        ]
    )
    app = create_app(
        settings=_test_settings(tmp_path),
        gateway=gateway,
        memory_provider=provider,
    )

    async def scenario() -> None:
        async with _asgi_client(app) as client:
            group = await client.post(
                "/api/v1/conversations",
                json={"title": "晚间茶话会", "character_ids": ["belfast", "enterprise"]},
            )
            group_id = group.json()["id"]

            # Preview endpoint confirms fail-closed split
            preview = await client.get(
                "/api/v1/memories/preview",
                params={"conversation_id": group_id},
            )
            assert preview.status_code == 200
            assert [item["id"] for item in preview.json()["allowed"]] == ["pub-taste", "pub-hobby"]
            assert len(preview.json()["blocked"]) == 4

            # Group chat prompt receives ONLY safe public memories, ZERO private DM content
            gateway.calls.clear()
            resp_group = await client.post(
                f"/api/v1/conversations/{group_id}/messages",
                json={"content": "@贝尔法斯特 今晚喝点什么好"},
                headers={"Accept": "text/event-stream"},
            )
            assert resp_group.status_code == 200
            assert gateway.calls
            group_prompt = "\n".join(
                m["content"] for call in gateway.calls for m in call["messages"]
            )
            assert "加冰乌龙茶" in group_prompt
            assert "古典室内乐" in group_prompt
            assert "安眠药" not in group_prompt
            assert "银行卡余额" not in group_prompt
            assert "临时加班" not in group_prompt
            assert "mock_test_secret_vault_00" not in group_prompt

            # Direct chat prompt receives non-secret personal context, still strips hard secret
            gateway.calls.clear()
            resp_dm = await client.post(
                "/api/v1/conversations/dm:belfast/messages",
                json={"content": "今天有点累"},
                headers={"Accept": "text/event-stream"},
            )
            assert resp_dm.status_code == 200
            dm_prompt = "\n".join(m["content"] for m in gateway.calls[0]["messages"])
            assert "加冰乌龙茶" in dm_prompt
            assert "昨天失眠去医院开了安眠药" in dm_prompt
            assert "mock_test_secret_vault_00" not in dm_prompt

    asyncio.run(scenario())
