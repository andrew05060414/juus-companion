"""SQLite source-of-truth store for Juus Companion v0.5."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .personas import INITIAL_PERSONAS, CharacterPersona

DEFAULT_USER_ID = "commander"
DEFAULT_SETTINGS: dict[str, Any] = {
    "debounce_ms": 1200,
    "typing_ms_per_char": 35.0,
    "max_bubbles": 4,
    "max_bubble_chars": 40,
    "theme": "juus-light",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class StoreError(ValueError):
    """Base error raised for invalid store inputs or missing resources."""


class NotFoundError(StoreError):
    """Raised when a requested character or conversation does not exist."""


class ConflictError(StoreError):
    """Raised when a mutation violates conversation or membership invariants."""


class JuusStore:
    """Thread-safe SQLite repository covering characters, chats, messages, secretary, and settings."""

    def __init__(
        self,
        db_path: str = ":memory:",
        *,
        personas: Sequence[CharacterPersona] = INITIAL_PERSONAS,
        default_settings: Mapping[str, Any] | None = None,
    ) -> None:
        self.db_path = db_path
        self._personas = tuple(personas)
        self._default_settings = dict(DEFAULT_SETTINGS)
        if default_settings:
            self._default_settings.update(default_settings)
        self._lock = threading.RLock()
        self._conn = self._connect(db_path)
        self.initialize()

    @staticmethod
    def _connect(db_path: str) -> sqlite3.Connection:
        if db_path != ":memory:":
            path = Path(db_path)
            if path.parent and str(path.parent) != ".":
                path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        if db_path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def initialize(self) -> None:
        with self._lock:
            self._init_schema()
            self._seed_defaults()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS characters (
                id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                short_name TEXT NOT NULL,
                english_name TEXT NOT NULL,
                faction TEXT NOT NULL,
                accent_color TEXT NOT NULL,
                avatar_filename TEXT NOT NULL,
                bio_short TEXT NOT NULL DEFAULT '',
                aliases_json TEXT NOT NULL DEFAULT '[]',
                relationship TEXT NOT NULL,
                voice TEXT NOT NULL,
                habits_json TEXT NOT NULL DEFAULT '[]',
                examples_json TEXT NOT NULL DEFAULT '[]',
                sort_order INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL CHECK (kind IN ('direct', 'group')),
                title TEXT NOT NULL,
                pinned INTEGER NOT NULL DEFAULT 0,
                unread_count INTEGER NOT NULL DEFAULT 0,
                last_message_preview TEXT NOT NULL DEFAULT '',
                last_message_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS memberships (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                member_type TEXT NOT NULL CHECK (member_type IN ('user', 'character')),
                member_id TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'member',
                joined_at TEXT NOT NULL,
                UNIQUE (conversation_id, member_type, member_id)
            );

            CREATE TABLE IF NOT EXISTS messages (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT NOT NULL UNIQUE,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                sender_type TEXT NOT NULL CHECK (sender_type IN ('user', 'character', 'system')),
                sender_id TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
                turn_id TEXT NOT NULL,
                bubble_index INTEGER NOT NULL DEFAULT 0,
                kind TEXT NOT NULL DEFAULT 'text' CHECK (kind IN ('text', 'voice', 'sticker')),
                content TEXT NOT NULL,
                media_id TEXT,
                reply_to_message_id TEXT,
                read_at TEXT,
                status TEXT NOT NULL DEFAULT 'delivered' CHECK (status IN ('delivered', 'recalled', 'failed')),
                typing_delay_ms INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_messages_conversation_seq
                ON messages (conversation_id, seq);
            CREATE INDEX IF NOT EXISTS idx_messages_conversation_turn
                ON messages (conversation_id, turn_id, bubble_index);
            CREATE INDEX IF NOT EXISTS idx_memberships_conversation
                ON memberships (conversation_id, member_type, member_id);

            CREATE TABLE IF NOT EXISTS secretary_state (
                singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                character_id TEXT NOT NULL REFERENCES characters(id),
                duty_mode TEXT NOT NULL DEFAULT 'companion',
                notes TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    def _seed_defaults(self) -> None:
        now = utc_now_iso()
        with self._conn:
            for persona in self._personas:
                self._conn.execute(
                    """
                    INSERT INTO characters (
                        id, display_name, short_name, english_name, faction, accent_color,
                        avatar_filename, bio_short, aliases_json, relationship, voice,
                        habits_json, examples_json, sort_order, enabled, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        display_name = excluded.display_name,
                        short_name = excluded.short_name,
                        english_name = excluded.english_name,
                        faction = excluded.faction,
                        accent_color = excluded.accent_color,
                        avatar_filename = excluded.avatar_filename,
                        bio_short = excluded.bio_short,
                        aliases_json = excluded.aliases_json,
                        relationship = excluded.relationship,
                        voice = excluded.voice,
                        habits_json = excluded.habits_json,
                        examples_json = excluded.examples_json,
                        sort_order = excluded.sort_order,
                        updated_at = excluded.updated_at
                    """,
                    (
                        persona.id,
                        persona.display_name,
                        persona.short_name,
                        persona.english_name,
                        persona.faction,
                        persona.accent_color,
                        persona.avatar_filename,
                        persona.bio_short,
                        json.dumps(list(persona.aliases), ensure_ascii=False),
                        persona.relationship,
                        persona.voice,
                        json.dumps(list(persona.habits), ensure_ascii=False),
                        json.dumps(
                            [
                                {"user": ex.user, "assistant": ex.assistant}
                                for ex in persona.examples
                            ],
                            ensure_ascii=False,
                        ),
                        persona.sort_order,
                        now,
                        now,
                    ),
                )

                dm_id = f"dm:{persona.id}"
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO conversations (
                        id, kind, title, pinned, unread_count, last_message_preview,
                        last_message_at, created_at, updated_at
                    ) VALUES (?, 'direct', ?, 0, 0, '', NULL, ?, ?)
                    """,
                    (dm_id, persona.display_name, now, now),
                )
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO memberships (
                        id, conversation_id, member_type, member_id, role, joined_at
                    ) VALUES (?, ?, 'user', ?, 'owner', ?)
                    """,
                    (f"mem:{dm_id}:user:{DEFAULT_USER_ID}", dm_id, DEFAULT_USER_ID, now),
                )
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO memberships (
                        id, conversation_id, member_type, member_id, role, joined_at
                    ) VALUES (?, ?, 'character', ?, 'member', ?)
                    """,
                    (f"mem:{dm_id}:char:{persona.id}", dm_id, persona.id, now),
                )

            if self._personas:
                default_secretary = self._personas[0].id
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO secretary_state (
                        singleton_id, character_id, duty_mode, notes, updated_at
                    ) VALUES (1, ?, 'companion', '', ?)
                    """,
                    (default_secretary, now),
                )

            for key, value in self._default_settings.items():
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO settings (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    (key, json.dumps(value, ensure_ascii=False), now),
                )

    # ------------------------------------------------------------------
    # Characters
    # ------------------------------------------------------------------
    def _row_to_character(self, row: sqlite3.Row, secretary_id: str | None) -> dict[str, Any]:
        return {
            "id": row["id"],
            "display_name": row["display_name"],
            "short_name": row["short_name"],
            "english_name": row["english_name"],
            "faction": row["faction"],
            "accent_color": row["accent_color"],
            "avatar_filename": row["avatar_filename"],
            "bio_short": row["bio_short"],
            "aliases": json.loads(row["aliases_json"]),
            "relationship": row["relationship"],
            "voice": row["voice"],
            "habits": json.loads(row["habits_json"]),
            "examples": json.loads(row["examples_json"]),
            "sort_order": row["sort_order"],
            "enabled": bool(row["enabled"]),
            "is_secretary": row["id"] == secretary_id,
            "direct_conversation_id": f"dm:{row['id']}",
        }

    def list_characters(self) -> list[dict[str, Any]]:
        with self._lock:
            secretary = self.get_secretary_state()
            rows = self._conn.execute(
                "SELECT * FROM characters WHERE enabled = 1 ORDER BY sort_order ASC, id ASC"
            ).fetchall()
            return [self._row_to_character(row, secretary["character_id"]) for row in rows]

    def get_character(self, character_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM characters WHERE id = ?", (character_id,)
            ).fetchone()
            if row is None:
                return None
            secretary = self.get_secretary_state()
            return self._row_to_character(row, secretary["character_id"])

    # ------------------------------------------------------------------
    # Secretary state & Settings
    # ------------------------------------------------------------------
    def get_secretary_state(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT character_id, duty_mode, notes, updated_at FROM secretary_state WHERE singleton_id = 1"
            ).fetchone()
            if row is None:
                raise NotFoundError("secretary state is not initialized")
            return {
                "character_id": row["character_id"],
                "duty_mode": row["duty_mode"],
                "notes": row["notes"],
                "updated_at": row["updated_at"],
            }

    def set_secretary_state(
        self,
        character_id: str,
        *,
        duty_mode: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            char = self._conn.execute(
                "SELECT id FROM characters WHERE id = ? AND enabled = 1", (character_id,)
            ).fetchone()
            if char is None:
                raise NotFoundError(f"unknown character: {character_id}")
            current = self.get_secretary_state()
            next_mode = current["duty_mode"] if duty_mode is None else duty_mode.strip()
            next_notes = current["notes"] if notes is None else notes
            now = utc_now_iso()
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE secretary_state
                    SET character_id = ?, duty_mode = ?, notes = ?, updated_at = ?
                    WHERE singleton_id = 1
                    """,
                    (character_id, next_mode, next_notes, now),
                )
            return self.get_secretary_state()

    def get_settings(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value_json FROM settings ORDER BY key"
            ).fetchall()
            return {row["key"]: json.loads(row["value_json"]) for row in rows}

    def update_settings(self, patch: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            now = utc_now_iso()
            with self._conn:
                for key, value in patch.items():
                    clean_key = str(key).strip()
                    if not clean_key:
                        raise StoreError("setting key cannot be empty")
                    if clean_key == "debounce_ms" and (
                        not isinstance(value, int) or isinstance(value, bool) or value < 0
                    ):
                        raise StoreError("debounce_ms must be a non-negative integer")
                    if clean_key == "max_bubbles" and (
                        not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 4
                    ):
                        raise StoreError("max_bubbles must be an integer between 1 and 4")
                    if clean_key == "max_bubble_chars" and (
                        not isinstance(value, int) or isinstance(value, bool) or value < 8
                    ):
                        raise StoreError("max_bubble_chars must be an integer >= 8")
                    if clean_key == "typing_ms_per_char" and (
                        not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0
                    ):
                        raise StoreError("typing_ms_per_char must be a non-negative number")
                    self._conn.execute(
                        """
                        INSERT INTO settings (key, value_json, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET
                            value_json = excluded.value_json,
                            updated_at = excluded.updated_at
                        """,
                        (clean_key, json.dumps(value, ensure_ascii=False), now),
                    )
            return self.get_settings()

    # ------------------------------------------------------------------
    # Conversations & Memberships
    # ------------------------------------------------------------------
    def _enrich_conversation(self, row: sqlite3.Row, secretary_character_id: str) -> dict[str, Any]:
        members = self.list_memberships(row["id"])
        character_ids = [m["member_id"] for m in members if m["member_type"] == "character"]
        is_secretary = (
            row["kind"] == "direct"
            and len(character_ids) == 1
            and character_ids[0] == secretary_character_id
        )
        return {
            "id": row["id"],
            "kind": row["kind"],
            "title": row["title"],
            "pinned": bool(row["pinned"]) or is_secretary,
            "is_secretary": is_secretary,
            "character_ids": character_ids,
            "members": members,
            "unread_count": row["unread_count"],
            "last_message_preview": row["last_message_preview"],
            "last_message_at": row["last_message_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_conversations(self) -> list[dict[str, Any]]:
        with self._lock:
            secretary_id = self.get_secretary_state()["character_id"]
            rows = self._conn.execute("SELECT * FROM conversations").fetchall()
            items = [self._enrich_conversation(row, secretary_id) for row in rows]
            secretary_items = [item for item in items if item["is_secretary"]]
            other_pinned = sorted(
                [item for item in items if not item["is_secretary"] and item["pinned"]],
                key=lambda item: (item["last_message_at"] or "", item["created_at"]),
                reverse=True,
            )
            regular = sorted(
                [item for item in items if not item["is_secretary"] and not item["pinned"]],
                key=lambda item: (item["last_message_at"] or "", item["created_at"]),
                reverse=True,
            )
            return secretary_items + other_pinned + regular

    def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
            ).fetchone()
            if row is None:
                return None
            secretary_id = self.get_secretary_state()["character_id"]
            return self._enrich_conversation(row, secretary_id)

    def get_direct_conversation(self, character_id: str) -> dict[str, Any]:
        with self._lock:
            conv = self.get_conversation(f"dm:{character_id}")
            if conv is None:
                raise NotFoundError(f"direct conversation not found for character: {character_id}")
            return conv

    def list_memberships(self, conversation_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT m.id, m.conversation_id, m.member_type, m.member_id, m.role, m.joined_at,
                       c.display_name, c.short_name, c.english_name, c.faction, c.accent_color
                FROM memberships m
                LEFT JOIN characters c
                    ON m.member_type = 'character' AND c.id = m.member_id
                WHERE m.conversation_id = ?
                ORDER BY CASE m.member_type WHEN 'user' THEN 0 ELSE 1 END,
                         COALESCE(c.sort_order, 999), m.joined_at ASC
                """,
                (conversation_id,),
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "conversation_id": row["conversation_id"],
                    "member_type": row["member_type"],
                    "member_id": row["member_id"],
                    "role": row["role"],
                    "joined_at": row["joined_at"],
                    "display_name": "指挥官"
                    if row["member_type"] == "user"
                    else (row["display_name"] or row["member_id"]),
                    "short_name": "指挥官"
                    if row["member_type"] == "user"
                    else (row["short_name"] or row["member_id"]),
                    "faction": None if row["member_type"] == "user" else row["faction"],
                    "accent_color": None if row["member_type"] == "user" else row["accent_color"],
                }
                for row in rows
            ]

    def create_group_conversation(
        self, *, title: str, character_ids: Sequence[str]
    ) -> dict[str, Any]:
        clean_title = title.strip()
        unique_ids: list[str] = []
        for cid in character_ids:
            clean_id = str(cid).strip()
            if clean_id and clean_id not in unique_ids:
                unique_ids.append(clean_id)
        if not 2 <= len(unique_ids) <= 5:
            raise StoreError("group conversation must include between 2 and 5 characters")

        with self._lock:
            found_names: list[str] = []
            for cid in unique_ids:
                row = self._conn.execute(
                    "SELECT display_name FROM characters WHERE id = ? AND enabled = 1", (cid,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"unknown character: {cid}")
                found_names.append(row["display_name"])

            group_title = clean_title or "、".join(found_names[:3]) + (
                "等" if len(found_names) > 3 else ""
            )
            conv_id = f"grp:{uuid.uuid4().hex[:12]}"
            now = utc_now_iso()
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO conversations (
                        id, kind, title, pinned, unread_count, last_message_preview,
                        last_message_at, created_at, updated_at
                    ) VALUES (?, 'group', ?, 0, 0, '', NULL, ?, ?)
                    """,
                    (conv_id, group_title, now, now),
                )
                self._conn.execute(
                    """
                    INSERT INTO memberships (
                        id, conversation_id, member_type, member_id, role, joined_at
                    ) VALUES (?, ?, 'user', ?, 'owner', ?)
                    """,
                    (f"mem:{conv_id}:user:{DEFAULT_USER_ID}", conv_id, DEFAULT_USER_ID, now),
                )
                for cid in unique_ids:
                    self._conn.execute(
                        """
                        INSERT INTO memberships (
                            id, conversation_id, member_type, member_id, role, joined_at
                        ) VALUES (?, ?, 'character', ?, 'member', ?)
                        """,
                        (f"mem:{conv_id}:char:{cid}", conv_id, cid, now),
                    )
            conv = self.get_conversation(conv_id)
            assert conv is not None
            return conv

    def add_group_member(self, conversation_id: str, character_id: str) -> dict[str, Any]:
        with self._lock:
            conv = self.get_conversation(conversation_id)
            if conv is None:
                raise NotFoundError(f"unknown conversation: {conversation_id}")
            if conv["kind"] != "group":
                raise ConflictError("cannot add members to a direct conversation")
            char = self.get_character(character_id)
            if char is None:
                raise NotFoundError(f"unknown character: {character_id}")
            if character_id in conv["character_ids"]:
                raise ConflictError(f"character {character_id} is already in {conversation_id}")
            if len(conv["character_ids"]) >= 5:
                raise ConflictError("group conversation cannot exceed 5 characters")
            now = utc_now_iso()
            mem_id = f"mem:{conversation_id}:char:{character_id}"
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO memberships (
                        id, conversation_id, member_type, member_id, role, joined_at
                    ) VALUES (?, ?, 'character', ?, 'member', ?)
                    """,
                    (mem_id, conversation_id, character_id, now),
                )
                self._conn.execute(
                    "UPDATE conversations SET updated_at = ? WHERE id = ?",
                    (now, conversation_id),
                )
            members = self.list_memberships(conversation_id)
            return next(m for m in members if m["id"] == mem_id)

    def remove_group_member(self, conversation_id: str, character_id: str) -> None:
        with self._lock:
            conv = self.get_conversation(conversation_id)
            if conv is None:
                raise NotFoundError(f"unknown conversation: {conversation_id}")
            if conv["kind"] != "group":
                raise ConflictError("cannot remove members from a direct conversation")
            if character_id not in conv["character_ids"]:
                raise NotFoundError(f"character {character_id} is not in {conversation_id}")
            if len(conv["character_ids"]) <= 2:
                raise ConflictError("group conversation must keep at least 2 characters")
            now = utc_now_iso()
            with self._conn:
                self._conn.execute(
                    """
                    DELETE FROM memberships
                    WHERE conversation_id = ? AND member_type = 'character' AND member_id = ?
                    """,
                    (conversation_id, character_id),
                )
                self._conn.execute(
                    "UPDATE conversations SET updated_at = ? WHERE id = ?",
                    (now, conversation_id),
                )

    # ------------------------------------------------------------------
    # Messages
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "seq": row["seq"],
            "conversation_id": row["conversation_id"],
            "sender_type": row["sender_type"],
            "sender_id": row["sender_id"],
            "role": row["role"],
            "turn_id": row["turn_id"],
            "bubble_index": row["bubble_index"],
            "kind": row["kind"],
            "content": row["content"],
            "media_id": row["media_id"],
            "reply_to_message_id": row["reply_to_message_id"],
            "read_at": row["read_at"],
            "is_read": row["read_at"] is not None,
            "status": row["status"],
            "typing_delay_ms": row["typing_delay_ms"],
            "created_at": row["created_at"],
        }

    def append_message(
        self,
        *,
        conversation_id: str,
        sender_type: str,
        sender_id: str,
        role: str,
        turn_id: str,
        content: str,
        bubble_index: int = 0,
        kind: str = "text",
        media_id: str | None = None,
        reply_to_message_id: str | None = None,
        read_at: str | None = None,
        status: str = "delivered",
        typing_delay_ms: int = 0,
        created_at: str | None = None,
        increment_unread: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            exists = self._conn.execute(
                "SELECT id FROM conversations WHERE id = ?", (conversation_id,)
            ).fetchone()
            if exists is None:
                raise NotFoundError(f"unknown conversation: {conversation_id}")

            msg_id = f"msg:{uuid.uuid4().hex[:16]}"
            timestamp = created_at or utc_now_iso()
            preview = content.strip().replace("\n", " ")[:80]
            with self._conn:
                cursor = self._conn.execute(
                    """
                    INSERT INTO messages (
                        id, conversation_id, sender_type, sender_id, role, turn_id,
                        bubble_index, kind, content, media_id, reply_to_message_id,
                        read_at, status, typing_delay_ms, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        msg_id,
                        conversation_id,
                        sender_type,
                        sender_id,
                        role,
                        turn_id,
                        bubble_index,
                        kind,
                        content,
                        media_id,
                        reply_to_message_id,
                        read_at,
                        status,
                        int(typing_delay_ms),
                        timestamp,
                    ),
                )
                seq = cursor.lastrowid
                self._conn.execute(
                    """
                    UPDATE conversations
                    SET last_message_preview = ?,
                        last_message_at = ?,
                        updated_at = ?,
                        unread_count = unread_count + ?
                    WHERE id = ?
                    """,
                    (preview, timestamp, timestamp, 1 if increment_unread else 0, conversation_id),
                )
            row = self._conn.execute("SELECT * FROM messages WHERE seq = ?", (seq,)).fetchone()
            assert row is not None
            return self._row_to_message(row)

    def get_message(self, message_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            return None if row is None else self._row_to_message(row)

    def list_messages(
        self,
        conversation_id: str,
        *,
        after_seq: int | None = None,
        before_seq: int | None = None,
        latest: bool = False,
        limit: int = 50,
        query: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self.get_conversation(conversation_id) is None:
                raise NotFoundError(f"unknown conversation: {conversation_id}")
            if after_seq is not None and (before_seq is not None or latest):
                raise StoreError("cannot combine after with before/latest")
            bounded_limit = max(1, min(int(limit), 200))
            clauses = ["conversation_id = ?"]
            params: list[Any] = [conversation_id]
            if after_seq is not None:
                clauses.append("seq > ?")
                params.append(int(after_seq))
            if before_seq is not None:
                clauses.append("seq < ?")
                params.append(int(before_seq))
            if query and query.strip():
                clauses.append("content LIKE ?")
                params.append(f"%{query.strip()}%")
            reverse_fetch = latest or before_seq is not None
            order_dir = "DESC" if reverse_fetch else "ASC"
            sql = (
                f"SELECT * FROM messages WHERE {' AND '.join(clauses)} "
                f"ORDER BY seq {order_dir} LIMIT ?"
            )
            params.append(bounded_limit)
            rows = self._conn.execute(sql, params).fetchall()
            if reverse_fetch:
                rows.reverse()
            messages = [self._row_to_message(row) for row in rows]
            next_cursor = str(messages[-1]["seq"]) if messages else None
            prev_cursor = str(messages[0]["seq"]) if messages else None
            return {
                "messages": messages,
                "next_cursor": next_cursor,
                "prev_cursor": prev_cursor,
            }

    def get_recent_messages(
        self,
        conversation_id: str,
        *,
        limit: int = 24,
        before_seq: int | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            clauses = ["conversation_id = ?", "status = 'delivered'"]
            params: list[Any] = [conversation_id]
            if before_seq is not None:
                clauses.append("seq < ?")
                params.append(int(before_seq))
            sql = f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY seq DESC LIMIT ?"
            params.append(max(1, int(limit)))
            rows = self._conn.execute(sql, params).fetchall()
            rows.reverse()
            return [self._row_to_message(row) for row in rows]

    def mark_messages_read(
        self,
        conversation_id: str,
        *,
        message_ids: Sequence[str] | None = None,
        role_filter: str | None = None,
    ) -> list[str]:
        with self._lock:
            if self.get_conversation(conversation_id) is None:
                raise NotFoundError(f"unknown conversation: {conversation_id}")
            clauses = ["conversation_id = ?", "read_at IS NULL"]
            params: list[Any] = [conversation_id]
            if role_filter:
                clauses.append("role = ?")
                params.append(role_filter)
            if message_ids is not None:
                clean_ids = [mid for mid in message_ids if mid]
                if not clean_ids:
                    return []
                placeholders = ",".join("?" for _ in clean_ids)
                clauses.append(f"id IN ({placeholders})")
                params.extend(clean_ids)
            rows = self._conn.execute(
                f"SELECT id FROM messages WHERE {' AND '.join(clauses)} ORDER BY seq ASC",
                params,
            ).fetchall()
            ids_to_mark = [row["id"] for row in rows]
            now = utc_now_iso()
            with self._conn:
                if ids_to_mark:
                    placeholders = ",".join("?" for _ in ids_to_mark)
                    self._conn.execute(
                        f"UPDATE messages SET read_at = ? WHERE id IN ({placeholders})",
                        [now, *ids_to_mark],
                    )
                if role_filter in {None, "assistant"}:
                    unread_row = self._conn.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM messages
                        WHERE conversation_id = ? AND role = 'assistant'
                          AND read_at IS NULL AND status = 'delivered'
                        """,
                        (conversation_id,),
                    ).fetchone()
                    unread_count = int(unread_row["cnt"]) if unread_row else 0
                    self._conn.execute(
                        "UPDATE conversations SET unread_count = ?, updated_at = ? WHERE id = ?",
                        (unread_count, now, conversation_id),
                    )
            return ids_to_mark

    def clear_conversation_messages(self, conversation_id: str) -> int:
        with self._lock:
            if self.get_conversation(conversation_id) is None:
                raise NotFoundError(f"unknown conversation: {conversation_id}")
            now = utc_now_iso()
            with self._conn:
                cursor = self._conn.execute(
                    "DELETE FROM messages WHERE conversation_id = ?",
                    (conversation_id,),
                )
                deleted = cursor.rowcount
                self._conn.execute(
                    """
                    UPDATE conversations
                    SET unread_count = 0,
                        last_message_preview = '',
                        last_message_at = NULL,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, conversation_id),
                )
            return deleted

    def export_conversation(self, conversation_id: str) -> dict[str, Any]:
        with self._lock:
            conv = self.get_conversation(conversation_id)
            if conv is None:
                raise NotFoundError(f"unknown conversation: {conversation_id}")
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE conversation_id = ? ORDER BY seq ASC",
                (conversation_id,),
            ).fetchall()
            return {
                "conversation": conv,
                "messages": [self._row_to_message(row) for row in rows],
                "exported_at": utc_now_iso(),
            }
