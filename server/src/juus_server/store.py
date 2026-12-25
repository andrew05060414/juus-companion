"""SQLite source-of-truth store for Juus Companion v0.5."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .director import DEFAULT_RELATIONSHIPS, CharacterRelationship, canonical_pair_key
from .personas import INITIAL_PERSONAS, CharacterPersona

DEFAULT_USER_ID = "commander"
VALID_PROACTIVE_REASONS: tuple[str, ...] = (
    "idle_game_event",
    "weather_change",
    "light_greeting",
    "juus_moment",
)
_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
DEFAULT_SETTINGS: dict[str, Any] = {
    "debounce_ms": 1200,
    "typing_ms_per_char": 35.0,
    "max_bubbles": 4,
    "max_bubble_chars": 40,
    "theme": "juus-light",
    "troubleshooting_mode": False,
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

            CREATE TABLE IF NOT EXISTS character_relationships (
                pair_key TEXT PRIMARY KEY,
                char_a TEXT NOT NULL REFERENCES characters(id),
                char_b TEXT NOT NULL REFERENCES characters(id),
                warmth REAL NOT NULL DEFAULT 0.5,
                banter REAL NOT NULL DEFAULT 0.3,
                shared_memes_json TEXT NOT NULL DEFAULT '[]',
                interaction_count INTEGER NOT NULL DEFAULT 0,
                last_interaction_at TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS proactive_configs (
                character_id TEXT PRIMARY KEY REFERENCES characters(id),
                enabled INTEGER NOT NULL DEFAULT 1,
                daily_limit INTEGER NOT NULL DEFAULT 3,
                base_cooldown_minutes INTEGER NOT NULL DEFAULT 120,
                dnd_start TEXT NOT NULL DEFAULT '23:00',
                dnd_end TEXT NOT NULL DEFAULT '08:00',
                allowed_reasons_json TEXT NOT NULL DEFAULT '["idle_game_event","weather_change","light_greeting","juus_moment"]',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS proactive_states (
                character_id TEXT PRIMARY KEY REFERENCES characters(id),
                consecutive_unanswered INTEGER NOT NULL DEFAULT 0,
                daily_date TEXT NOT NULL DEFAULT '',
                daily_sent_count INTEGER NOT NULL DEFAULT 0,
                last_proactive_at TEXT,
                last_user_reply_at TEXT,
                silenced_at TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS delivery_ledger (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT NOT NULL UNIQUE,
                device_id TEXT NOT NULL DEFAULT 'default',
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                character_id TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT 'chat',
                channel TEXT NOT NULL DEFAULT 'ntfy',
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'pushed', 'failed', 'acked')),
                attempt_count INTEGER NOT NULL DEFAULT 0,
                last_attempt_at TEXT,
                last_error TEXT,
                acked_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (device_id, message_id)
            );

            CREATE INDEX IF NOT EXISTS idx_delivery_ledger_device_seq
                ON delivery_ledger (device_id, seq);
            CREATE INDEX IF NOT EXISTS idx_delivery_ledger_device_status
                ON delivery_ledger (device_id, status, seq);

            CREATE TABLE IF NOT EXISTS mcp_approvals (
                id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL UNIQUE,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                character_id TEXT NOT NULL REFERENCES characters(id),
                tool_name TEXT NOT NULL,
                tier TEXT NOT NULL CHECK (tier IN ('L1', 'L2')),
                arguments_json TEXT NOT NULL DEFAULT '{}',
                reason TEXT NOT NULL DEFAULT '',
                dry_run_json TEXT,
                diff_json TEXT,
                revision TEXT,
                requires_double_confirm INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'executed', 'rejected', 'failed')),
                decision_note TEXT,
                result_json TEXT,
                error_text TEXT,
                created_at TEXT NOT NULL,
                decided_at TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_mcp_approvals_conv_created
                ON mcp_approvals (conversation_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_mcp_approvals_status
                ON mcp_approvals (status, created_at DESC);

            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'unknown',
                source TEXT NOT NULL DEFAULT 'direct_chat',
                conversation_id TEXT,
                tags_json TEXT NOT NULL DEFAULT '[]',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_memories_created
                ON memories (created_at DESC);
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

            persona_ids = {persona.id for persona in self._personas}
            default_reasons_json = json.dumps(list(VALID_PROACTIVE_REASONS), ensure_ascii=False)
            for persona in self._personas:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO proactive_configs (
                        character_id, enabled, daily_limit, base_cooldown_minutes,
                        dnd_start, dnd_end, allowed_reasons_json, updated_at
                    ) VALUES (?, 1, 3, 120, '23:00', '08:00', ?, ?)
                    """,
                    (persona.id, default_reasons_json, now),
                )
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO proactive_states (
                        character_id, consecutive_unanswered, daily_date, daily_sent_count,
                        last_proactive_at, last_user_reply_at, silenced_at, updated_at
                    ) VALUES (?, 0, '', 0, NULL, NULL, NULL, ?)
                    """,
                    (persona.id, now),
                )

            for rel in DEFAULT_RELATIONSHIPS:
                if rel.char_a in persona_ids and rel.char_b in persona_ids:
                    char_a, char_b = sorted((rel.char_a, rel.char_b))
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO character_relationships (
                            pair_key, char_a, char_b, warmth, banter, shared_memes_json,
                            interaction_count, last_interaction_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?)
                        """,
                        (
                            canonical_pair_key(char_a, char_b),
                            char_a,
                            char_b,
                            rel.warmth,
                            rel.banter,
                            json.dumps(list(rel.shared_memes), ensure_ascii=False),
                            now,
                        ),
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
                    if clean_key == "troubleshooting_mode" and not isinstance(value, bool):
                        raise StoreError("troubleshooting_mode must be a boolean")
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

    # ------------------------------------------------------------------
    # Lightweight Inter-Character Relationships
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_relationship(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "pair_key": row["pair_key"],
            "char_a": row["char_a"],
            "char_b": row["char_b"],
            "warmth": float(row["warmth"]),
            "banter": float(row["banter"]),
            "shared_memes": json.loads(row["shared_memes_json"]),
            "interaction_count": int(row["interaction_count"]),
            "last_interaction_at": row["last_interaction_at"],
            "updated_at": row["updated_at"],
        }

    def list_relationships(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM character_relationships ORDER BY pair_key ASC"
            ).fetchall()
            return [self._row_to_relationship(row) for row in rows]

    def get_relationship_map(self) -> dict[str, CharacterRelationship]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM character_relationships").fetchall()
            result: dict[str, CharacterRelationship] = {}
            for row in rows:
                rel = CharacterRelationship(
                    char_a=row["char_a"],
                    char_b=row["char_b"],
                    warmth=float(row["warmth"]),
                    banter=float(row["banter"]),
                    shared_memes=tuple(json.loads(row["shared_memes_json"])),
                    interaction_count=int(row["interaction_count"]),
                )
                result[row["pair_key"]] = rel
            return result

    def get_relationship(self, char_a: str, char_b: str) -> dict[str, Any] | None:
        if char_a == char_b:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM character_relationships WHERE pair_key = ?",
                (canonical_pair_key(char_a, char_b),),
            ).fetchone()
            return None if row is None else self._row_to_relationship(row)

    def upsert_relationship(
        self,
        char_a: str,
        char_b: str,
        *,
        warmth: float | None = None,
        banter: float | None = None,
        shared_memes: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        clean_a = char_a.strip()
        clean_b = char_b.strip()
        if not clean_a or not clean_b or clean_a == clean_b:
            raise StoreError("relationship requires two distinct characters")
        first, second = sorted((clean_a, clean_b))
        pair_key = canonical_pair_key(first, second)

        with self._lock:
            for cid in (first, second):
                if self.get_character(cid) is None:
                    raise NotFoundError(f"unknown character: {cid}")
            existing = self.get_relationship(first, second)
            next_warmth = (
                (existing["warmth"] if existing is not None else 0.5)
                if warmth is None
                else float(warmth)
            )
            next_banter = (
                (existing["banter"] if existing is not None else 0.3)
                if banter is None
                else float(banter)
            )
            if not 0.0 <= next_warmth <= 1.0 or not 0.0 <= next_banter <= 1.0:
                raise StoreError("warmth and banter must be between 0.0 and 1.0")
            if shared_memes is None:
                next_memes = list(existing["shared_memes"]) if existing is not None else []
            else:
                next_memes = [str(m).strip() for m in shared_memes if str(m).strip()][:8]
            now = utc_now_iso()
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO character_relationships (
                        pair_key, char_a, char_b, warmth, banter, shared_memes_json,
                        interaction_count, last_interaction_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?)
                    ON CONFLICT(pair_key) DO UPDATE SET
                        warmth = excluded.warmth,
                        banter = excluded.banter,
                        shared_memes_json = excluded.shared_memes_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        pair_key,
                        first,
                        second,
                        round(next_warmth, 4),
                        round(next_banter, 4),
                        json.dumps(next_memes, ensure_ascii=False),
                        now,
                    ),
                )
            updated = self.get_relationship(first, second)
            assert updated is not None
            return updated

    def record_character_interaction(
        self, char_a: str, char_b: str, *, interacted_at: str | None = None
    ) -> dict[str, Any] | None:
        clean_a = char_a.strip()
        clean_b = char_b.strip()
        if not clean_a or not clean_b or clean_a == clean_b:
            return None
        first, second = sorted((clean_a, clean_b))
        pair_key = canonical_pair_key(first, second)
        now = interacted_at or utc_now_iso()
        with self._lock:
            if self.get_character(first) is None or self.get_character(second) is None:
                return None
            existing = self.get_relationship(first, second)
            warmth = min(1.0, round((existing["warmth"] if existing else 0.5) + 0.01, 4))
            banter = existing["banter"] if existing else 0.3
            memes_json = json.dumps(
                existing["shared_memes"] if existing else [], ensure_ascii=False
            )
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO character_relationships (
                        pair_key, char_a, char_b, warmth, banter, shared_memes_json,
                        interaction_count, last_interaction_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(pair_key) DO UPDATE SET
                        warmth = excluded.warmth,
                        interaction_count = character_relationships.interaction_count + 1,
                        last_interaction_at = excluded.last_interaction_at,
                        updated_at = excluded.updated_at
                    """,
                    (pair_key, first, second, warmth, banter, memes_json, now, now),
                )
            return self.get_relationship(first, second)

    # ------------------------------------------------------------------
    # Proactive Bubbling Configs & Backoff States
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_proactive_config(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "character_id": row["character_id"],
            "enabled": bool(row["enabled"]),
            "daily_limit": int(row["daily_limit"]),
            "base_cooldown_minutes": int(row["base_cooldown_minutes"]),
            "dnd_start": row["dnd_start"],
            "dnd_end": row["dnd_end"],
            "allowed_reasons": json.loads(row["allowed_reasons_json"]),
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_proactive_state(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "character_id": row["character_id"],
            "consecutive_unanswered": int(row["consecutive_unanswered"]),
            "daily_date": row["daily_date"],
            "daily_sent_count": int(row["daily_sent_count"]),
            "last_proactive_at": row["last_proactive_at"],
            "last_user_reply_at": row["last_user_reply_at"],
            "silenced_at": row["silenced_at"],
            "updated_at": row["updated_at"],
        }

    def list_proactive_configs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT pc.*
                FROM proactive_configs pc
                JOIN characters c ON c.id = pc.character_id
                ORDER BY c.sort_order ASC, c.id ASC
                """
            ).fetchall()
            return [self._row_to_proactive_config(row) for row in rows]

    def get_proactive_config(self, character_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM proactive_configs WHERE character_id = ?",
                (character_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"unknown character: {character_id}")
            return self._row_to_proactive_config(row)

    def update_proactive_config(
        self, character_id: str, patch: Mapping[str, Any]
    ) -> dict[str, Any]:
        with self._lock:
            current = self.get_proactive_config(character_id)
            enabled = current["enabled"]
            daily_limit = current["daily_limit"]
            base_cooldown_minutes = current["base_cooldown_minutes"]
            dnd_start = current["dnd_start"]
            dnd_end = current["dnd_end"]
            allowed_reasons = list(current["allowed_reasons"])

            if "enabled" in patch and patch["enabled"] is not None:
                if not isinstance(patch["enabled"], bool):
                    raise StoreError("enabled must be a boolean")
                enabled = patch["enabled"]
            if "daily_limit" in patch and patch["daily_limit"] is not None:
                val = patch["daily_limit"]
                if not isinstance(val, int) or isinstance(val, bool) or not 0 <= val <= 20:
                    raise StoreError("daily_limit must be an integer between 0 and 20")
                daily_limit = val
            if "base_cooldown_minutes" in patch and patch["base_cooldown_minutes"] is not None:
                val = patch["base_cooldown_minutes"]
                if not isinstance(val, int) or isinstance(val, bool) or not 1 <= val <= 1440:
                    raise StoreError("base_cooldown_minutes must be an integer between 1 and 1440")
                base_cooldown_minutes = val
            if "dnd_start" in patch and patch["dnd_start"] is not None:
                val = str(patch["dnd_start"]).strip()
                if not _HHMM_RE.match(val):
                    raise StoreError("dnd_start must use HH:MM 24-hour format")
                dnd_start = val
            if "dnd_end" in patch and patch["dnd_end"] is not None:
                val = str(patch["dnd_end"]).strip()
                if not _HHMM_RE.match(val):
                    raise StoreError("dnd_end must use HH:MM 24-hour format")
                dnd_end = val
            if "allowed_reasons" in patch and patch["allowed_reasons"] is not None:
                raw_reasons = patch["allowed_reasons"]
                if not isinstance(raw_reasons, Sequence) or isinstance(raw_reasons, (str, bytes)):
                    raise StoreError("allowed_reasons must be a list of valid proactive reasons")
                cleaned: list[str] = []
                for item in raw_reasons:
                    reason = str(item).strip()
                    if reason not in VALID_PROACTIVE_REASONS:
                        raise StoreError(f"unsupported proactive reason: {reason}")
                    if reason not in cleaned:
                        cleaned.append(reason)
                allowed_reasons = cleaned

            now = utc_now_iso()
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE proactive_configs
                    SET enabled = ?, daily_limit = ?, base_cooldown_minutes = ?,
                        dnd_start = ?, dnd_end = ?, allowed_reasons_json = ?, updated_at = ?
                    WHERE character_id = ?
                    """,
                    (
                        1 if enabled else 0,
                        daily_limit,
                        base_cooldown_minutes,
                        dnd_start,
                        dnd_end,
                        json.dumps(allowed_reasons, ensure_ascii=False),
                        now,
                        character_id,
                    ),
                )
            return self.get_proactive_config(character_id)

    def get_proactive_state(self, character_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM proactive_states WHERE character_id = ?",
                (character_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"unknown character: {character_id}")
            return self._row_to_proactive_state(row)

    def record_proactive_sent(
        self,
        character_id: str,
        *,
        local_date: str,
        sent_at: str | None = None,
        silence_threshold: int = 4,
    ) -> dict[str, Any]:
        with self._lock:
            current = self.get_proactive_state(character_id)
            timestamp = sent_at or utc_now_iso()
            next_unanswered = int(current["consecutive_unanswered"]) + 1
            next_daily_count = (
                int(current["daily_sent_count"]) + 1 if current["daily_date"] == local_date else 1
            )
            silenced_at = timestamp if next_unanswered >= silence_threshold else None
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE proactive_states
                    SET consecutive_unanswered = ?,
                        daily_date = ?,
                        daily_sent_count = ?,
                        last_proactive_at = ?,
                        silenced_at = COALESCE(silenced_at, ?),
                        updated_at = ?
                    WHERE character_id = ?
                    """,
                    (
                        next_unanswered,
                        local_date,
                        next_daily_count,
                        timestamp,
                        silenced_at,
                        timestamp,
                        character_id,
                    ),
                )
            return self.get_proactive_state(character_id)

    def record_user_reply_for_proactive(
        self, character_ids: Sequence[str], *, replied_at: str | None = None
    ) -> None:
        clean_ids = [cid.strip() for cid in character_ids if cid and cid.strip()]
        if not clean_ids:
            return
        timestamp = replied_at or utc_now_iso()
        with self._lock:
            with self._conn:
                for cid in dict.fromkeys(clean_ids):
                    self._conn.execute(
                        """
                        UPDATE proactive_states
                        SET consecutive_unanswered = 0,
                            last_user_reply_at = ?,
                            silenced_at = NULL,
                            updated_at = ?
                        WHERE character_id = ?
                        """,
                        (timestamp, timestamp, cid),
                    )

    # ------------------------------------------------------------------
    # Server-side Delivery Confirmation Ledger (Offline Catch-up + ntfy)
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_delivery(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "seq": int(row["seq"]),
            "device_id": row["device_id"],
            "conversation_id": row["conversation_id"],
            "message_id": row["message_id"],
            "character_id": row["character_id"],
            "reason": row["reason"],
            "channel": row["channel"],
            "status": row["status"],
            "attempt_count": int(row["attempt_count"]),
            "last_attempt_at": row["last_attempt_at"],
            "last_error": row["last_error"],
            "acked_at": row["acked_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def enqueue_delivery(
        self,
        *,
        device_id: str = "default",
        conversation_id: str,
        message_id: str,
        character_id: str,
        reason: str = "chat",
        channel: str = "ntfy",
        created_at: str | None = None,
    ) -> dict[str, Any]:
        clean_device = device_id.strip() or "default"
        now = created_at or utc_now_iso()
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM delivery_ledger WHERE device_id = ? AND message_id = ?",
                (clean_device, message_id),
            ).fetchone()
            if existing is not None:
                return self._row_to_delivery(existing)

            if self.get_conversation(conversation_id) is None:
                raise NotFoundError(f"unknown conversation: {conversation_id}")
            if self.get_message(message_id) is None:
                raise NotFoundError(f"unknown message: {message_id}")

            delivery_id = f"dlv:{uuid.uuid4().hex[:16]}"
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO delivery_ledger (
                        id, device_id, conversation_id, message_id, character_id,
                        reason, channel, status, attempt_count, last_attempt_at,
                        last_error, acked_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, NULL, NULL, NULL, ?, ?)
                    """,
                    (
                        delivery_id,
                        clean_device,
                        conversation_id,
                        message_id,
                        character_id,
                        reason,
                        channel,
                        now,
                        now,
                    ),
                )
            row = self._conn.execute(
                "SELECT * FROM delivery_ledger WHERE id = ?", (delivery_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_delivery(row)

    def get_delivery(self, delivery_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM delivery_ledger WHERE id = ?", (delivery_id,)
            ).fetchone()
            return None if row is None else self._row_to_delivery(row)

    def record_delivery_attempt(
        self,
        delivery_id: str,
        *,
        succeeded: bool,
        error: str | None = None,
        attempted_at: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            existing = self.get_delivery(delivery_id)
            if existing is None:
                raise NotFoundError(f"unknown delivery: {delivery_id}")
            if existing["status"] == "acked":
                return existing
            now = attempted_at or utc_now_iso()
            next_status = "pushed" if succeeded else "failed"
            sanitized_error = None if succeeded else (error or "push failed")[:300]
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE delivery_ledger
                    SET status = ?,
                        attempt_count = attempt_count + 1,
                        last_attempt_at = ?,
                        last_error = ?,
                        updated_at = ?
                    WHERE id = ? AND status != 'acked'
                    """,
                    (next_status, now, sanitized_error, now, delivery_id),
                )
            updated = self.get_delivery(delivery_id)
            assert updated is not None
            return updated

    def list_retryable_deliveries(
        self,
        *,
        device_id: str | None = None,
        max_attempts: int = 5,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self._lock:
            clauses = ["status IN ('pending', 'failed')", "attempt_count < ?"]
            params: list[Any] = [max(1, int(max_attempts))]
            if device_id:
                clauses.append("device_id = ?")
                params.append(device_id.strip())
            params.append(max(1, min(int(limit), 200)))
            rows = self._conn.execute(
                f"SELECT * FROM delivery_ledger WHERE {' AND '.join(clauses)} ORDER BY seq ASC LIMIT ?",
                params,
            ).fetchall()
            return [self._row_to_delivery(row) for row in rows]

    def sync_deliveries(
        self,
        *,
        device_id: str = "default",
        after_seq: int | None = None,
        limit: int = 50,
        include_acked: bool = False,
    ) -> dict[str, Any]:
        """Cursor-based catch-up for offline clients without auto-acknowledging items."""
        clean_device = device_id.strip() or "default"
        bounded_limit = max(1, min(int(limit), 200))
        with self._lock:
            clauses = ["d.device_id = ?"]
            params: list[Any] = [clean_device]
            if not include_acked:
                clauses.append("d.status != 'acked'")
            if after_seq is not None:
                clauses.append("d.seq > ?")
                params.append(int(after_seq))
            params.append(bounded_limit)
            rows = self._conn.execute(
                f"""
                SELECT d.*
                FROM delivery_ledger d
                WHERE {" AND ".join(clauses)}
                ORDER BY d.seq ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
            items: list[dict[str, Any]] = []
            for row in rows:
                delivery = self._row_to_delivery(row)
                msg = self.get_message(delivery["message_id"])
                items.append({"delivery": delivery, "message": msg})

            pending_row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM delivery_ledger
                WHERE device_id = ? AND status != 'acked'
                """,
                (clean_device,),
            ).fetchone()
            pending_count = int(pending_row["cnt"]) if pending_row else 0
            next_cursor = (
                str(items[-1]["delivery"]["seq"])
                if items
                else (str(after_seq) if after_seq is not None else None)
            )
            return {
                "device_id": clean_device,
                "items": items,
                "next_cursor": next_cursor,
                "pending_count": pending_count,
            }

    def ack_delivery(
        self,
        delivery_id: str,
        *,
        device_id: str | None = None,
        acked_at: str | None = None,
    ) -> dict[str, Any]:
        """Idempotently acknowledge a delivery, preserving its original acked_at timestamp."""
        with self._lock:
            existing = self.get_delivery(delivery_id)
            if existing is None:
                raise NotFoundError(f"unknown delivery: {delivery_id}")
            if device_id and existing["device_id"] != device_id.strip():
                raise NotFoundError(f"unknown delivery for device: {delivery_id}")
            if existing["status"] == "acked":
                return existing
            now = acked_at or utc_now_iso()
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE delivery_ledger
                    SET status = 'acked',
                        acked_at = COALESCE(acked_at, ?),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, now, delivery_id),
                )
            updated = self.get_delivery(delivery_id)
            assert updated is not None
            return updated

    def ack_deliveries_batch(
        self,
        *,
        device_id: str = "default",
        delivery_ids: Sequence[str] | None = None,
        up_to_seq: int | None = None,
        acked_at: str | None = None,
    ) -> dict[str, Any]:
        """Idempotently acknowledge multiple deliveries by IDs or ledger cursor ceiling."""
        clean_device = device_id.strip() or "default"
        if not delivery_ids and up_to_seq is None:
            raise StoreError("provide delivery_ids or up_to_seq to acknowledge deliveries")
        now = acked_at or utc_now_iso()
        with self._lock:
            clauses = ["device_id = ?", "status != 'acked'"]
            params: list[Any] = [clean_device]
            if delivery_ids:
                clean_ids = [item.strip() for item in delivery_ids if item and item.strip()]
                if not clean_ids:
                    return {"device_id": clean_device, "acked_ids": [], "pending_count": 0}
                placeholders = ",".join("?" for _ in clean_ids)
                clauses.append(f"id IN ({placeholders})")
                params.extend(clean_ids)
            if up_to_seq is not None:
                clauses.append("seq <= ?")
                params.append(int(up_to_seq))
            rows = self._conn.execute(
                f"SELECT id FROM delivery_ledger WHERE {' AND '.join(clauses)} ORDER BY seq ASC",
                params,
            ).fetchall()
            acked_ids = [row["id"] for row in rows]
            if acked_ids:
                placeholders = ",".join("?" for _ in acked_ids)
                with self._conn:
                    self._conn.execute(
                        f"""
                        UPDATE delivery_ledger
                        SET status = 'acked',
                            acked_at = COALESCE(acked_at, ?),
                            updated_at = ?
                        WHERE id IN ({placeholders})
                        """,
                        [now, now, *acked_ids],
                    )
            pending_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM delivery_ledger WHERE device_id = ? AND status != 'acked'",
                (clean_device,),
            ).fetchone()
            pending_count = int(pending_row["cnt"]) if pending_row else 0
            return {
                "device_id": clean_device,
                "acked_ids": acked_ids,
                "pending_count": pending_count,
            }

    # ------------------------------------------------------------------
    # MCP Approval Cards (Stage 3 L1/L2 Security Gate)
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_mcp_approval(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "request_id": row["request_id"],
            "conversation_id": row["conversation_id"],
            "character_id": row["character_id"],
            "tool_name": row["tool_name"],
            "tier": row["tier"],
            "arguments": json.loads(row["arguments_json"]),
            "reason": row["reason"],
            "dry_run_result": json.loads(row["dry_run_json"]) if row["dry_run_json"] else None,
            "diff": json.loads(row["diff_json"]) if row["diff_json"] else None,
            "revision": row["revision"],
            "requires_double_confirm": bool(row["requires_double_confirm"]),
            "status": row["status"],
            "decision_note": row["decision_note"],
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "error": row["error_text"],
            "created_at": row["created_at"],
            "decided_at": row["decided_at"],
            "updated_at": row["updated_at"],
        }

    def create_mcp_approval(
        self,
        *,
        request_id: str,
        conversation_id: str,
        character_id: str,
        tool_name: str,
        tier: str,
        arguments: Mapping[str, Any],
        reason: str = "",
        dry_run_result: Mapping[str, Any] | None = None,
        diff: Sequence[Mapping[str, Any]] | None = None,
        revision: str | None = None,
        requires_double_confirm: bool = False,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        if tier not in {"L1", "L2"}:
            raise StoreError(f"approval tier must be L1 or L2, got {tier!r}")
        with self._lock:
            if self.get_conversation(conversation_id) is None:
                raise NotFoundError(f"unknown conversation: {conversation_id}")
            if self.get_character(character_id) is None:
                raise NotFoundError(f"unknown character: {character_id}")
            now = created_at or utc_now_iso()
            approval_id = f"apr:{uuid.uuid4().hex[:12]}"
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO mcp_approvals (
                        id, request_id, conversation_id, character_id, tool_name, tier,
                        arguments_json, reason, dry_run_json, diff_json, revision,
                        requires_double_confirm, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        approval_id,
                        request_id,
                        conversation_id,
                        character_id,
                        tool_name,
                        tier,
                        json.dumps(dict(arguments), ensure_ascii=False),
                        reason,
                        json.dumps(dict(dry_run_result), ensure_ascii=False)
                        if dry_run_result is not None
                        else None,
                        json.dumps([dict(item) for item in diff], ensure_ascii=False)
                        if diff is not None
                        else None,
                        revision,
                        1 if requires_double_confirm else 0,
                        now,
                        now,
                    ),
                )
            created = self.get_mcp_approval(approval_id)
            assert created is not None
            return created

    def get_mcp_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM mcp_approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
            return self._row_to_mcp_approval(row) if row is not None else None

    def list_mcp_approvals(
        self,
        *,
        conversation_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 200))
        clauses: list[str] = []
        params: list[Any] = []
        if conversation_id:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(safe_limit)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM mcp_approvals
                {where}
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._row_to_mcp_approval(row) for row in rows]

    def update_mcp_approval_status(
        self,
        approval_id: str,
        *,
        status: str,
        decision_note: str | None = None,
        result: Mapping[str, Any] | None = None,
        error_text: str | None = None,
        decided_at: str | None = None,
    ) -> dict[str, Any]:
        if status not in {"pending", "executed", "rejected", "failed"}:
            raise StoreError(f"invalid approval status: {status!r}")
        with self._lock:
            existing = self.get_mcp_approval(approval_id)
            if existing is None:
                raise NotFoundError(f"unknown approval: {approval_id}")
            now = decided_at or utc_now_iso()
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE mcp_approvals
                    SET status = ?,
                        decision_note = ?,
                        result_json = ?,
                        error_text = ?,
                        decided_at = COALESCE(decided_at, ?),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        status,
                        decision_note,
                        json.dumps(dict(result), ensure_ascii=False)
                        if result is not None
                        else None,
                        error_text,
                        now,
                        now,
                        approval_id,
                    ),
                )
            updated = self.get_mcp_approval(approval_id)
            assert updated is not None
            return updated

    # ------------------------------------------------------------------
    # Local Read-Only Memory Records (paired with Chronicle + Privacy Gate)
    # ------------------------------------------------------------------
    def add_memory(
        self,
        *,
        content: str,
        category: str = "unknown",
        source: str = "direct_chat",
        conversation_id: str | None = None,
        tags: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
        memory_id: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        clean = content.strip()
        if not clean:
            raise StoreError("memory content cannot be empty")
        now = created_at or utc_now_iso()
        mid = memory_id or f"mem:{uuid.uuid4().hex[:12]}"
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO memories (
                        id, content, category, source, conversation_id, tags_json, metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        content = excluded.content,
                        category = excluded.category,
                        source = excluded.source,
                        conversation_id = excluded.conversation_id,
                        tags_json = excluded.tags_json,
                        metadata_json = excluded.metadata_json
                    """,
                    (
                        mid,
                        clean,
                        category.strip().lower() or "unknown",
                        source.strip().lower() or "direct_chat",
                        conversation_id,
                        json.dumps([str(t) for t in tags if str(t).strip()], ensure_ascii=False),
                        json.dumps(dict(metadata or {}), ensure_ascii=False),
                        now,
                    ),
                )
            row = self._conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
            assert row is not None
            return {
                "id": row["id"],
                "content": row["content"],
                "category": row["category"],
                "source": row["source"],
                "conversation_id": row["conversation_id"],
                "tags": json.loads(row["tags_json"]),
                "metadata": json.loads(row["metadata_json"]),
                "created_at": row["created_at"],
            }

    def list_memories(self, *, limit: int = 50) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 200))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM memories ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "content": row["content"],
                    "category": row["category"],
                    "source": row["source"],
                    "conversation_id": row["conversation_id"],
                    "tags": json.loads(row["tags_json"]),
                    "metadata": json.loads(row["metadata_json"]),
                    "created_at": row["created_at"],
                }
                for row in rows
            ]
