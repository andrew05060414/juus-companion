"""Local SQLite file that keeps native-chat history across restarts."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

Lane = tuple[str, str]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    character_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    at TEXT NOT NULL
)
"""


class HistoryError(RuntimeError):
    """The history file cannot be read or written."""


class HistoryStore:
    """One row per message; each append is its own committed transaction."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HistoryError(f"聊天记录目录无法创建：{path.parent}（{exc}）") from exc
        with self._transaction() as connection:
            connection.execute(_SCHEMA)

    def load(self) -> dict[Lane, list[dict[str, str]]]:
        lanes: dict[Lane, list[dict[str, str]]] = {}
        with self._transaction() as connection:
            for character_id, model_id, role, content, row_id, at in connection.execute(
                "SELECT character_id, model_id, role, content, id, at FROM messages ORDER BY seq"
            ):
                row = {"role": role, "content": content, "id": row_id, "at": at}
                if role == "assistant":
                    row["model_id"] = model_id
                lanes.setdefault((character_id, model_id), []).append(row)
        return lanes

    def append(self, lane: Lane, row: dict[str, str]) -> None:
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO messages (id, character_id, model_id, role, content, at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (row["id"], *lane, row["role"], row["content"], row["at"]),
            )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        # A connection per call keeps this safe across the web server's threads.
        try:
            with closing(sqlite3.connect(self.path)) as connection, connection:
                yield connection
        except sqlite3.Error as exc:
            raise HistoryError(f"聊天记录无法读写：{self.path}（{exc}）") from exc
