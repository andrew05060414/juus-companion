"""SQLite store unit tests covering schema, groups, read receipts, and restart recovery."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from juus_server.store import ConflictError, JuusStore, NotFoundError, StoreError


def test_store_initializes_all_required_tables_and_five_characters(tmp_path: Path) -> None:
    db_file = tmp_path / "juus.sqlite3"
    store = JuusStore(str(db_file))
    try:
        conn = sqlite3.connect(db_file)
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        conn.close()
        assert {
            "characters",
            "conversations",
            "memberships",
            "messages",
            "secretary_state",
            "settings",
        } <= tables

        characters = store.list_characters()
        assert [c["id"] for c in characters] == [
            "belfast",
            "enterprise",
            "ulrich",
            "kearsarge",
            "moskva",
        ]
        assert sum(1 for c in characters if c["is_secretary"]) == 1
        assert store.get_secretary_state()["character_id"] == "belfast"

        conversations = store.list_conversations()
        assert len(conversations) == 5
        assert all(conv["kind"] == "direct" for conv in conversations)
        assert conversations[0]["id"] == "dm:belfast"
        assert conversations[0]["is_secretary"] is True
    finally:
        store.close()


def test_store_group_crud_and_validation() -> None:
    store = JuusStore(":memory:")
    try:
        with pytest.raises(StoreError):
            store.create_group_conversation(title="人数不足", character_ids=["belfast"])

        group = store.create_group_conversation(
            title="港区夜宵小群", character_ids=["belfast", "ulrich", "moskva"]
        )
        assert group["kind"] == "group"
        assert group["title"] == "港区夜宵小群"
        assert set(group["character_ids"]) == {"belfast", "ulrich", "moskva"}

        added = store.add_group_member(group["id"], "kearsarge")
        assert added["member_id"] == "kearsarge"
        assert "kearsarge" in store.get_conversation(group["id"])["character_ids"]

        with pytest.raises(ConflictError):
            store.add_group_member(group["id"], "kearsarge")

        store.remove_group_member(group["id"], "ulrich")
        assert "ulrich" not in store.get_conversation(group["id"])["character_ids"]

        # Removing down to 2 characters succeeds, but shrinking below 2 is rejected.
        store.remove_group_member(group["id"], "kearsarge")
        assert len(store.get_conversation(group["id"])["character_ids"]) == 2
        with pytest.raises(ConflictError, match="at least 2 characters"):
            store.remove_group_member(group["id"], "belfast")

        with pytest.raises(ConflictError):
            store.add_group_member("dm:belfast", "enterprise")

        with pytest.raises(NotFoundError):
            store.create_group_conversation(title="未知角色", character_ids=["belfast", "nobody"])
    finally:
        store.close()


def test_store_persists_state_across_restart(tmp_path: Path) -> None:
    db_file = tmp_path / "restart.sqlite3"
    store1 = JuusStore(str(db_file))
    try:
        store1.set_secretary_state("moskva", duty_mode="companion", notes="夜班值守")
        store1.update_settings({"debounce_ms": 650, "theme": "juus-dark"})
        group = store1.create_group_conversation(
            title="科研茶话会", character_ids=["kearsarge", "belfast"]
        )
        m1 = store1.append_message(
            conversation_id="dm:moskva",
            sender_type="user",
            sender_id="commander",
            role="user",
            turn_id="turn:u1",
            content="今晚雪大吗？",
        )
        m2 = store1.append_message(
            conversation_id="dm:moskva",
            sender_type="character",
            sender_id="moskva",
            role="assistant",
            turn_id="turn:a1",
            bubble_index=0,
            content="风不小，别往外跑了。",
            typing_delay_ms=420,
            increment_unread=True,
        )
        m3 = store1.append_message(
            conversation_id="dm:moskva",
            sender_type="character",
            sender_id="moskva",
            role="assistant",
            turn_id="turn:a1",
            bubble_index=1,
            content="先倒杯热的。",
            typing_delay_ms=310,
            increment_unread=True,
        )
        store1.mark_messages_read("dm:moskva", message_ids=[m1["id"]], role_filter="user")
        group_id = group["id"]
    finally:
        store1.close()

    # Reopen from the same SQLite file to verify full restart recovery.
    store2 = JuusStore(str(db_file))
    try:
        secretary = store2.get_secretary_state()
        assert secretary["character_id"] == "moskva"
        assert secretary["notes"] == "夜班值守"

        settings = store2.get_settings()
        assert settings["debounce_ms"] == 650
        assert settings["theme"] == "juus-dark"

        reloaded_group = store2.get_conversation(group_id)
        assert reloaded_group is not None
        assert reloaded_group["title"] == "科研茶话会"
        assert set(reloaded_group["character_ids"]) == {"kearsarge", "belfast"}

        dm = store2.get_conversation("dm:moskva")
        assert dm is not None
        assert dm["is_secretary"] is True
        assert dm["unread_count"] == 2
        assert dm["last_message_preview"] == "先倒杯热的。"

        page = store2.list_messages("dm:moskva", limit=10)
        assert [msg["id"] for msg in page["messages"]] == [m1["id"], m2["id"], m3["id"]]
        assert page["messages"][0]["is_read"] is True
        assert page["messages"][1]["is_read"] is False
        assert page["messages"][1]["turn_id"] == "turn:a1"
        assert [msg["bubble_index"] for msg in page["messages"][1:]] == [0, 1]

        search_page = store2.list_messages("dm:moskva", query="热")
        assert [msg["id"] for msg in search_page["messages"]] == [m3["id"]]

        marked = store2.mark_messages_read("dm:moskva", role_filter="assistant")
        assert set(marked) == {m2["id"], m3["id"]}
        assert store2.get_conversation("dm:moskva")["unread_count"] == 0
    finally:
        store2.close()
