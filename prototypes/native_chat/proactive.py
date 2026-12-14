"""Proactive messages and their delivery ledger (Issues #19, #20; ADR-0004 §6).

Everything lives in the same local SQLite file as the chat history, so a
restart neither loses a scheduled message nor sends it twice.

Job states::

    scheduled --tick, rules pass, model ok--> ready --client ack--> acked
        |  \\--model fails (attempts < 3): stays scheduled, retried later
        |   \\-model fails 3 times--> failed
        \\--rules block (off / quiet hours / daily cap / too late)--> skipped
    scheduled --user cancels--> cancelled

Rules decide *whether* to speak; the model only words the message. A blocked
greeting is dropped, never retried around the rules. A reminder the user asked
for is held until quiet hours end instead of being dropped.

``ready`` means the message is stored and waiting for the page. It stays
``ready`` (and is handed out again) until the page confirms it has shown it,
so a closed tab or lost response does not lose the message; the page drops
repeats by message ID.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from uuid import uuid4

from .engine import LocalChatEngine

TRIGGERS = ("greeting", "reminder")
MAX_ATTEMPTS = 3
RETRY_BASE_SECONDS = 30
STALE_GREETING = timedelta(hours=1)

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS proactive_settings (
        character_id TEXT PRIMARY KEY,
        enabled INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS outbox (
        seq INTEGER PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        request_key TEXT NOT NULL UNIQUE,
        character_id TEXT NOT NULL,
        model_id TEXT NOT NULL,
        trigger_type TEXT NOT NULL CHECK (trigger_type IN ('greeting', 'reminder')),
        note TEXT NOT NULL DEFAULT '',
        due_at TEXT NOT NULL,
        state TEXT NOT NULL CHECK (
            state IN ('scheduled', 'ready', 'acked', 'skipped', 'failed', 'cancelled')
        ),
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at TEXT NOT NULL,
        last_error TEXT NOT NULL DEFAULT '',
        message_id TEXT,
        content TEXT,
        deliveries INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        ready_at TEXT,
        acked_at TEXT
    )
    """,
)

_COLUMNS = (
    "id, request_key, character_id, model_id, trigger_type, note, due_at, state, attempts,"
    " next_attempt_at, last_error, message_id, content, deliveries, created_at, ready_at,"
    " acked_at"
)


class ProactiveError(ValueError):
    """A proactive request that the rules refuse."""


@dataclass(frozen=True, slots=True)
class ProactiveRules:
    """Conservative defaults: off per character, quiet 22:00-08:00, 2 a day."""

    quiet_start: time = time(22, 0)
    quiet_end: time = time(8, 0)
    daily_cap: int = 2

    @classmethod
    def from_env(cls) -> ProactiveRules:
        rules = cls()
        quiet = os.getenv("JUUS_PROACTIVE_QUIET_HOURS", "").strip()
        if quiet:
            start, end = (time.fromisoformat(part.strip()) for part in quiet.split("-", 1))
            rules = cls(quiet_start=start, quiet_end=end, daily_cap=rules.daily_cap)
        cap = os.getenv("JUUS_PROACTIVE_DAILY_CAP", "").strip()
        if cap:
            rules = cls(
                quiet_start=rules.quiet_start, quiet_end=rules.quiet_end, daily_cap=int(cap)
            )
        return rules

    def in_quiet_hours(self, local: datetime) -> bool:
        now = local.time()
        if self.quiet_start == self.quiet_end:
            return False
        if self.quiet_start < self.quiet_end:
            return self.quiet_start <= now < self.quiet_end
        return now >= self.quiet_start or now < self.quiet_end

    def quiet_end_after(self, local: datetime) -> datetime:
        end = local.replace(
            hour=self.quiet_end.hour, minute=self.quiet_end.minute, second=0, microsecond=0
        )
        return end if end > local else end + timedelta(days=1)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


class OutboxStore:
    """Proactive settings and the delivery ledger, in the chat history file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        with self._transaction() as connection:
            for statement in _SCHEMA:
                connection.execute(statement)

    # -- settings -----------------------------------------------------------
    def enabled(self, character_id: str) -> bool:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT enabled FROM proactive_settings WHERE character_id = ?", (character_id,)
            ).fetchone()
        return bool(row and row[0])

    def set_enabled(self, character_id: str, enabled: bool) -> None:
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO proactive_settings (character_id, enabled) VALUES (?, ?)"
                " ON CONFLICT(character_id) DO UPDATE SET enabled = excluded.enabled",
                (character_id, int(enabled)),
            )

    # -- jobs ---------------------------------------------------------------
    def add(
        self,
        *,
        request_key: str,
        character_id: str,
        model_id: str,
        trigger_type: str,
        note: str,
        due_at: datetime,
        now: datetime,
    ) -> dict:
        """Create a job once per ``request_key``; a repeated request returns the first."""
        with self._transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO outbox (id, request_key, character_id, model_id,"
                " trigger_type, note, due_at, state, next_attempt_at, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 'scheduled', ?, ?)",
                (
                    f"job-{uuid4().hex}",
                    request_key,
                    character_id,
                    model_id,
                    trigger_type,
                    note,
                    _iso(due_at),
                    _iso(due_at),
                    _iso(now),
                ),
            )
            return self._one(connection, "request_key = ?", (request_key,))

    def get(self, job_id: str) -> dict | None:
        with self._transaction() as connection:
            return self._one(connection, "id = ?", (job_id,))

    def due(self, now: datetime) -> list[dict]:
        with self._transaction() as connection:
            return self._many(
                connection,
                "state = 'scheduled' AND next_attempt_at <= ? ORDER BY seq",
                (_iso(now),),
            )

    def recent(self, limit: int = 10) -> list[dict]:
        with self._transaction() as connection:
            return self._many(connection, "1 = 1 ORDER BY seq DESC LIMIT ?", (limit,))

    def sent_since(self, character_id: str, since: datetime) -> int:
        with self._transaction() as connection:
            (count,) = connection.execute(
                "SELECT COUNT(*) FROM outbox WHERE character_id = ?"
                " AND state IN ('ready', 'acked') AND ready_at >= ?",
                (character_id, _iso(since)),
            ).fetchone()
        return int(count)

    def finish(self, job_id: str, state: str, reason: str) -> bool:
        with self._transaction() as connection:
            cursor = connection.execute(
                "UPDATE outbox SET state = ?, last_error = ? WHERE id = ? AND state = 'scheduled'",
                (state, reason, job_id),
            )
            return cursor.rowcount == 1

    def postpone(self, job_id: str, until: datetime, *, attempts: int, reason: str) -> None:
        with self._transaction() as connection:
            connection.execute(
                "UPDATE outbox SET next_attempt_at = ?, attempts = ?, last_error = ?"
                " WHERE id = ? AND state = 'scheduled'",
                (_iso(until), attempts, reason, job_id),
            )

    def claim(self, job: dict, *, attempts: int, retry_at: datetime) -> bool:
        """Reserve one attempt; fails if another tick already changed the job."""
        with self._transaction() as connection:
            cursor = connection.execute(
                "UPDATE outbox SET attempts = ?, next_attempt_at = ?"
                " WHERE id = ? AND state = 'scheduled' AND attempts = ?",
                (attempts, _iso(retry_at), job["id"], job["attempts"]),
            )
            return cursor.rowcount == 1

    def note_error(self, job_id: str, reason: str) -> None:
        with self._transaction() as connection:
            connection.execute(
                "UPDATE outbox SET last_error = ? WHERE id = ? AND state = 'scheduled'",
                (reason, job_id),
            )

    def mark_ready(
        self, job: dict, row: dict[str, str], *, save_message: bool, now: datetime
    ) -> bool:
        """Store the message and flip the job to ``ready`` in one transaction.

        If the job is no longer ``scheduled`` nothing is written, so a message
        can never be stored twice for one job.
        """
        with self._transaction() as connection:
            cursor = connection.execute(
                "UPDATE outbox SET state = 'ready', message_id = ?, content = ?, ready_at = ?,"
                " last_error = '' WHERE id = ? AND state = 'scheduled'",
                (row["id"], row["content"], _iso(now), job["id"]),
            )
            if cursor.rowcount != 1:
                return False
            if save_message:
                connection.execute(
                    "INSERT INTO messages (id, character_id, model_id, role, content, at)"
                    " VALUES (?, ?, ?, 'assistant', ?, ?)",
                    (row["id"], job["character_id"], job["model_id"], row["content"], row["at"]),
                )
            return True

    def hand_out(self) -> list[dict]:
        """Every message the page has not confirmed yet; counts each hand-out."""
        with self._transaction() as connection:
            items = self._many(connection, "state = 'ready' ORDER BY seq", ())
            connection.execute(
                "UPDATE outbox SET deliveries = deliveries + 1 WHERE state = 'ready'"
            )
        return items

    def composed_since(self, character_id: str, model_id: str, since: datetime) -> list[dict]:
        """Messages composed for one lane at or after ``since`` (page ack or not).

        Read-only: the WeChat bridge keeps its own send ledger, so the page's
        ``ready``/``acked`` handshake is not touched.
        """
        with self._transaction() as connection:
            return self._many(
                connection,
                "character_id = ? AND model_id = ? AND state IN ('ready', 'acked')"
                " AND ready_at >= ? ORDER BY ready_at, seq",
                (character_id, model_id, _iso(since)),
            )

    def by_message_id(self, message_id: str) -> dict | None:
        with self._transaction() as connection:
            return self._one(connection, "message_id = ?", (message_id,))

    def ack(self, message_ids: list[str], now: datetime) -> int:
        with self._transaction() as connection:
            total = 0
            for message_id in message_ids:
                total += connection.execute(
                    "UPDATE outbox SET state = 'acked', acked_at = ?"
                    " WHERE message_id = ? AND state = 'ready'",
                    (_iso(now), message_id),
                ).rowcount
        return total

    # -- helpers ------------------------------------------------------------
    def _one(self, connection: sqlite3.Connection, where: str, args: tuple) -> dict | None:
        rows = self._many(connection, where, args)
        return rows[0] if rows else None

    @staticmethod
    def _many(connection: sqlite3.Connection, where: str, args: tuple) -> list[dict]:
        names = [name.strip() for name in _COLUMNS.split(",")]
        cursor = connection.execute(f"SELECT {_COLUMNS} FROM outbox WHERE {where}", args)
        return [dict(zip(names, values, strict=True)) for values in cursor]

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self.path)) as connection, connection:
                yield connection
        except sqlite3.Error as exc:
            raise RuntimeError(f"主动发言记录无法读写：{self.path}（{exc}）") from exc


class ProactiveScheduler:
    """Runs due jobs through the rules, the model and the ledger."""

    def __init__(
        self,
        *,
        engine: LocalChatEngine,
        store: OutboxStore,
        rules: ProactiveRules | None = None,
        local_tz: tzinfo | None = None,
        clock=None,
    ) -> None:
        self.engine = engine
        self.store = store
        self.rules = rules or ProactiveRules()
        # None: read the system zone at each tick, so DST changes are followed.
        self.local_tz = local_tz
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()

    def settings(self) -> dict:
        return {
            "quiet_hours": f"{self.rules.quiet_start:%H:%M}-{self.rules.quiet_end:%H:%M}",
            "daily_cap": self.rules.daily_cap,
            "enabled": {
                persona["id"]: self.store.enabled(persona["id"])
                for persona in self.engine.list_personas()
            },
        }

    def set_enabled(self, character_id: str, enabled: bool) -> None:
        self.engine._persona(character_id)  # noqa: SLF001 - validates the ID
        self.store.set_enabled(character_id, enabled)

    def schedule(
        self,
        *,
        request_key: str,
        character_id: str,
        model_id: str,
        trigger_type: str,
        note: str = "",
        delay_seconds: int = 0,
    ) -> dict:
        self.engine._persona(character_id)  # noqa: SLF001 - validates the ID
        self.engine._profile(model_id)  # noqa: SLF001
        if not request_key.strip():
            raise ProactiveError("缺少请求编号")
        if trigger_type not in TRIGGERS:
            raise ProactiveError(f"不支持的主动类型：{trigger_type}")
        note = note.strip()[:80]
        if trigger_type == "reminder" and not note:
            raise ProactiveError("提醒要写清提醒什么")
        if not self.store.enabled(character_id):
            raise ProactiveError("这位角色的主动发言还没打开")
        now = self.clock()
        return self.store.add(
            request_key=request_key.strip(),
            character_id=character_id,
            model_id=model_id,
            trigger_type=trigger_type,
            note=note,
            due_at=now + timedelta(seconds=max(0, min(int(delay_seconds), 86_400))),
            now=now,
        )

    def cancel(self, job_id: str) -> bool:
        return self.store.finish(job_id, "cancelled", "用户取消")

    def tick(self) -> list[dict]:
        """Process every due job once; safe to call repeatedly or after a crash."""
        with self._lock:
            now = self.clock()
            return [self._run(job, now) for job in self.store.due(now)]

    def _run(self, job: dict, now: datetime) -> dict:
        local = now.astimezone(self.local_tz) if self.local_tz else now.astimezone()
        job_id = job["id"]
        if not self.store.enabled(job["character_id"]):
            self.store.finish(job_id, "skipped", "主动发言已关闭")
            return self.store.get(job_id)
        if self.rules.in_quiet_hours(local):
            if job["trigger_type"] == "reminder":
                until = self.rules.quiet_end_after(local)
                self.store.postpone(job_id, until, attempts=job["attempts"], reason="免打扰，延后")
            else:
                self.store.finish(job_id, "skipped", "免打扰时段")
            return self.store.get(job_id)
        if job["trigger_type"] == "greeting":
            if now - _parse(job["due_at"]) > STALE_GREETING:
                self.store.finish(job_id, "skipped", "错过时间太久")
                return self.store.get(job_id)
            day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
            if self.store.sent_since(job["character_id"], day_start) >= self.rules.daily_cap:
                self.store.finish(job_id, "skipped", "已到每日上限")
                return self.store.get(job_id)
        # Count the attempt and push the retry time *before* calling the model,
        # so a crash or a failed ledger write afterwards still uses up one of
        # the MAX_ATTEMPTS model calls instead of retrying forever.
        attempts = job["attempts"] + 1
        retry_at = now + timedelta(seconds=RETRY_BASE_SECONDS * 2 ** (attempts - 1))
        if not self.store.claim(job, attempts=attempts, retry_at=retry_at):
            return self.store.get(job_id)
        try:
            content = self.engine.compose_proactive(
                character_id=job["character_id"],
                model_id=job["model_id"],
                trigger_type=job["trigger_type"],
                note=job["note"],
            )
            row = self._message_row(job, content, now)
            if self.store.mark_ready(
                job, row, save_message=self.engine.is_saved_lane(job["model_id"]), now=now
            ):
                self.engine.show_saved_row((job["character_id"], job["model_id"]), row)
        except Exception as exc:  # noqa: BLE001 - model or ledger failure counts the same
            reason = str(exc)[:200] or exc.__class__.__name__
            try:
                if attempts >= MAX_ATTEMPTS:
                    self.store.finish(job_id, "failed", reason)
                else:
                    self.store.note_error(job_id, reason)
            except Exception:  # noqa: BLE001 - the claimed retry time already holds it back
                pass
        return self.store.get(job_id)

    @staticmethod
    def _message_row(job: dict, content: str, now: datetime) -> dict[str, str]:
        return {
            "role": "assistant",
            "content": content,
            "id": f"p-{uuid4().hex}",
            "at": _iso(now),
            "model_id": job["model_id"],
            "proactive": job["trigger_type"],
        }

    def hand_out(self) -> list[dict]:
        return [
            {
                "message_id": job["message_id"],
                "character_id": job["character_id"],
                "model_id": job["model_id"],
                "trigger_type": job["trigger_type"],
                "content": job["content"],
                "at": job["ready_at"],
            }
            for job in self.store.hand_out()
        ]

    def ack(self, message_ids: list[str]) -> int:
        return self.store.ack([str(item) for item in message_ids], self.clock())


class ProactiveTicker:
    """Background thread that calls ``tick`` every few seconds."""

    def __init__(self, scheduler: ProactiveScheduler, *, interval: float = 2.0) -> None:
        self.scheduler = scheduler
        self.interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="proactive-ticker", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.scheduler.tick()
            except Exception as exc:  # noqa: BLE001 - keep ticking; the job stays scheduled
                print(f"主动发言调度出错：{exc}", flush=True)
