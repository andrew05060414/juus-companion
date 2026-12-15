"""Native-chat companion as the bridge's reply backend.

- A WeChat message is one chat turn in the bound ``(character, model)`` lane,
  with the same long-term recall as the web page. Its user row and reply row
  get IDs derived from the WeChat message ID, so a retry or a restart reuses
  the saved reply instead of calling the model again.
- Proactive messages composed for a bound lane (web page "来找我" or any job
  in the outbox) are handed to the bridge, which sends them through the same
  pending/sending path as replies. The page's own ready/ack handshake is left
  alone; the bridge keeps its own record in its state file.
- Off unless ``enabled``; only contacts listed in ``contacts`` (and in the
  bridge allowlist) are answered; proactive per contact is off by default and
  still needs the character's proactive switch on the web page.
- No demo replies: if a bound model lane has no backend configured, the
  bridge refuses to start.
"""

from __future__ import annotations

import hashlib
import logging
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
SERVER_SRC = ROOT_DIR / "server" / "src"
if str(SERVER_SRC) not in sys.path:
    sys.path.insert(0, str(SERVER_SRC))

from juus_server.bubbles import parse_bubbles  # noqa: E402

from prototypes.native_chat.engine import LocalChatEngine  # noqa: E402
from prototypes.native_chat.history import HistoryError, HistoryStore  # noqa: E402
from prototypes.native_chat.models import GatewayRouter, load_model_profiles  # noqa: E402
from prototypes.native_chat.personas import PERSONA_BY_ID  # noqa: E402
from prototypes.native_chat.proactive import (  # noqa: E402
    OutboxStore,
    ProactiveRules,
    ProactiveScheduler,
    ProactiveTicker,
)

from .bridge import Skip  # noqa: E402

DB_NAME = "native-chat.sqlite3"
# Look back this far behind the watermark, in case two processes finish jobs out of order.
WATERMARK_SLACK = timedelta(minutes=10)
DEFAULT_MAX_AGE = {"greeting": 3600.0, "reminder": 6 * 3600.0}


class CompanionConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Binding:
    character_id: str
    model_id: str
    proactive: bool = False


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def bubbles_text(content: str) -> str:
    """WeChat gets one message; bubbles become lines."""
    return "\n".join(bubble.text for bubble in parse_bubbles(content).bubbles)


class CompanionBackend:
    def __init__(
        self,
        *,
        engine: LocalChatEngine,
        outbox: OutboxStore,
        contacts: dict[str, Binding],
        ticker: ProactiveTicker | None = None,
        max_age: dict[str, float] | None = None,
        clock=None,
    ) -> None:
        self.engine = engine
        self.outbox = outbox
        self.contacts = dict(contacts)
        self.ticker = ticker
        self.max_age = {**DEFAULT_MAX_AGE, **(max_age or {})}
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        if self.ticker is not None:
            self.ticker.start()

    def stop(self) -> None:
        if self.ticker is not None:
            self.ticker.stop()

    # -- replies ------------------------------------------------------------
    def reply(self, wx_thread_id: str, message_id: str, body: str) -> str:
        binding = self.contacts.get(wx_thread_id)
        if binding is None:
            raise Skip("contact is not bound to a companion")
        key = hashlib.sha256(
            f"{binding.character_id}|{binding.model_id}|{message_id}".encode()
        ).hexdigest()[:32]
        self.engine.refresh()  # the web page may have written to this lane meanwhile
        result = self.engine.send(
            character_id=binding.character_id,
            model_id=binding.model_id,
            user_text=body,
            include_context=False,
            include_memory=True,
            user_row_id=f"wx-u-{key}",
            reply_row_id=f"wx-a-{key}",
        )
        return "\n".join(bubble.text for bubble in result.bubbles)

    # -- proactive ----------------------------------------------------------
    def _proactive_lanes(self) -> dict[tuple[str, str], str]:
        return {
            (b.character_id, b.model_id): thread
            for thread, b in self.contacts.items()
            if b.proactive
        }

    def outgoing(self, cursor: dict | None) -> tuple[list[dict], dict]:
        """New proactive items since ``cursor`` (``hooked_at``, ``watermark``)."""
        now = self.clock()
        if not isinstance(cursor, dict) or not cursor.get("hooked_at"):
            # First run: never send messages composed before WeChat was hooked up.
            return [], {"hooked_at": _iso(now), "watermark": _iso(now)}
        hooked_at = datetime.fromisoformat(cursor["hooked_at"])
        watermark = datetime.fromisoformat(cursor.get("watermark") or cursor["hooked_at"])
        start = max(hooked_at, watermark - WATERMARK_SLACK)
        newest = watermark
        items: list[dict] = []
        for (character_id, model_id), thread in self._proactive_lanes().items():
            for job in self.outbox.composed_since(character_id, model_id, start):
                if not job["message_id"]:
                    continue
                items.append({"id": f"proactive:{job['message_id']}", "thread": thread,
                              "ref": job["message_id"]})
                newest = max(newest, datetime.fromisoformat(job["ready_at"]))
        return items, {"hooked_at": cursor["hooked_at"], "watermark": _iso(newest)}

    def proactive_text(self, ref: str) -> str:
        job = self.outbox.by_message_id(ref)
        if job is None or not job.get("content"):
            raise Skip("proactive message not found")
        thread = self._proactive_lanes().get((job["character_id"], job["model_id"]))
        if thread is None:
            raise Skip("lane no longer has proactive WeChat delivery")
        age = (self.clock() - datetime.fromisoformat(job["ready_at"])).total_seconds()
        if age > self.max_age.get(job["trigger_type"], DEFAULT_MAX_AGE["greeting"]):
            raise Skip(f"too_old: {job['trigger_type']} composed {int(age // 60)} min ago")
        return bubbles_text(job["content"])


def _bindings(raw: object) -> dict[str, Binding]:
    if not isinstance(raw, dict) or not raw:
        raise CompanionConfigError("companion.contacts must map WeChat thread IDs to a character")
    bindings: dict[str, Binding] = {}
    for thread, spec in raw.items():
        if not isinstance(spec, dict):
            raise CompanionConfigError(f"contact {thread}: expected an object")
        character_id = str(spec.get("character_id", ""))
        model_id = str(spec.get("model_id", ""))
        if character_id not in PERSONA_BY_ID:
            raise CompanionConfigError(f"contact {thread}: unknown character_id {character_id!r}")
        # Only a JSON true turns proactive on; "false", 1 or "yes" do not.
        bindings[str(thread)] = Binding(character_id, model_id, spec.get("proactive") is True)
    lanes = [(b.character_id, b.model_id) for b in bindings.values() if b.proactive]
    if len(lanes) != len(set(lanes)):
        raise CompanionConfigError("two contacts with proactive on share one character/model lane")
    return bindings


def build_backend(cfg: dict, logger: logging.Logger,
                  allowlist: set[str] | None = None) -> CompanionBackend:
    from prototypes.native_chat.run import load_env_file

    env_file = cfg.get("env_file")
    if env_file:
        load_env_file(Path(env_file))
    data_dir = cfg.get("data_dir")
    if not data_dir:
        raise CompanionConfigError("companion.data_dir is required (the native-chat data folder)")
    contacts = _bindings(cfg.get("contacts"))
    if allowlist is not None:
        # Replies and proactive messages alike go only to allow-listed contacts.
        dropped = [thread for thread in contacts if thread not in allowlist]
        if dropped:
            logger.warning("%d bound contact(s) are not in the allowlist; they get nothing: %s",
                           len(dropped), ", ".join(sorted(dropped)))
        contacts = {thread: b for thread, b in contacts.items() if thread in allowlist}
        if not contacts:
            raise CompanionConfigError("no bound contact is in the allowlist")

    profiles = load_model_profiles()
    by_id = {profile.id: profile for profile in profiles}
    for thread, binding in contacts.items():
        profile = by_id.get(binding.model_id)
        if profile is None:
            raise CompanionConfigError(f"contact {thread}: unknown model_id {binding.model_id!r}")
        if not profile.configured:
            raise CompanionConfigError(
                f"model lane {binding.model_id} has no backend configured; refusing to answer "
                "WeChat with demo replies")
    # A cut-off reply is an error (retried, never saved or sent): no half answers in WeChat.
    router = GatewayRouter.from_profiles(profiles, reject_cut_off=True)
    db_path = Path(data_dir) / DB_NAME
    try:
        engine = LocalChatEngine(router=router, store=HistoryStore(db_path))
    except HistoryError as exc:
        raise CompanionConfigError(str(exc)) from exc
    outbox = OutboxStore(db_path)
    ticker = None
    if any(b.proactive for b in contacts.values()):
        scheduler = ProactiveScheduler(engine=engine, store=outbox, rules=ProactiveRules.from_env())
        ticker = ProactiveTicker(scheduler, interval=float(cfg.get("proactive_tick_seconds", 2)))
    max_age = {k: float(v) for k, v in (cfg.get("proactive_max_age_seconds") or {}).items()}
    logger.info("Companion backend ready (%d contacts, proactive on for %d)",
                len(contacts), sum(b.proactive for b in contacts.values()))
    return CompanionBackend(engine=engine, outbox=outbox, contacts=contacts, ticker=ticker,
                            max_age=max_age)
