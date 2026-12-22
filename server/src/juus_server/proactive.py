"""Anti-spam proactive bubbling engine with exponential backoff and genuine-reason gating.

Rules:
- Per-character toggle, quiet/DND time window (supports overnight wrap), daily cap.
- Exponential backoff: effective cooldown scales by ``2 ** consecutive_unanswered``.
- Auto-silence: after 4 consecutive unanswered proactive messages, the character stays
  quiet until the commander replies again.
- Genuine companion reasons only (``idle_game_event``, ``weather_change``,
  ``light_greeting``, ``juus_moment``). Hard alarms / main-assistant calendar reminders
  are explicitly rejected so Juus never hijacks the primary assistant's alarm clock.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .bubbles import BubblePolicy, shape_reply
from .chat_engine import EventHub
from .gateway import AsyncModelGateway
from .personas import PERSONA_BY_ID, CharacterPersona
from .push import DeliveryDispatcher, PushResult
from .schedule import CharacterStatusSnapshot, ScheduleEngine, format_schedule_prompt_note
from .store import VALID_PROACTIVE_REASONS, JuusStore, NotFoundError, StoreError

MAX_CONSECUTIVE_UNANSWERED = 4

_REASON_LABELS: dict[str, str] = {
    "idle_game_event": "港区挂机动态",
    "weather_change": "天气变化",
    "light_greeting": "轻问候",
    "juus_moment": "JUUs 动态",
}


def _parse_hhmm(value: str) -> int:
    hours_s, minutes_s = value.strip().split(":")
    return int(hours_s) * 60 + int(minutes_s)


def is_in_dnd_window(local_dt: datetime, dnd_start: str, dnd_end: str) -> bool:
    """Return True if ``local_dt`` falls within [dnd_start, dnd_end), handling overnight wrap."""
    start_min = _parse_hhmm(dnd_start)
    end_min = _parse_hhmm(dnd_end)
    if start_min == end_min:
        return False
    current_min = local_dt.hour * 60 + local_dt.minute
    if start_min < end_min:
        return start_min <= current_min < end_min
    return current_min >= start_min or current_min < end_min


def compute_backoff_cooldown_minutes(
    base_cooldown_minutes: int, consecutive_unanswered: int
) -> int:
    """Scale proactive cooldown by ``2 ** consecutive_unanswered``."""
    exponent = max(0, int(consecutive_unanswered))
    return max(1, int(base_cooldown_minutes)) * (2**exponent)


def _parse_iso_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass(frozen=True, slots=True)
class ProactiveTrigger:
    character_id: str
    reason: str
    detail: str
    conversation_id: str | None = None
    device_id: str = "default"


@dataclass(frozen=True, slots=True)
class ProactiveDecision:
    allowed: bool
    block_reason: str | None
    effective_cooldown_minutes: int
    consecutive_unanswered: int
    daily_sent_count: int
    daily_limit: int
    next_eligible_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "block_reason": self.block_reason,
            "effective_cooldown_minutes": self.effective_cooldown_minutes,
            "consecutive_unanswered": self.consecutive_unanswered,
            "daily_sent_count": self.daily_sent_count,
            "daily_limit": self.daily_limit,
            "next_eligible_at": self.next_eligible_at.isoformat()
            if self.next_eligible_at is not None
            else None,
        }


@dataclass(slots=True)
class ProactiveRunResult:
    status: str  # "sent" | "blocked" | "skipped"
    character_id: str
    conversation_id: str
    reason: str
    decision: ProactiveDecision
    messages: list[dict[str, Any]] = field(default_factory=list)
    deliveries: list[dict[str, Any]] = field(default_factory=list)
    push_result: PushResult | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "character_id": self.character_id,
            "conversation_id": self.conversation_id,
            "reason": self.reason,
            "decision": self.decision.to_dict(),
            "messages": self.messages,
            "deliveries": self.deliveries,
            "push": {
                "delivered": self.push_result.delivered,
                "channel": self.push_result.channel,
                "status_code": self.push_result.status_code,
                "error": self.push_result.error,
            }
            if self.push_result is not None
            else None,
        }


def evaluate_proactive_eligibility(
    *,
    config: Mapping[str, Any],
    state: Mapping[str, Any],
    reason: str,
    detail: str,
    local_now: datetime,
    status_snapshot: CharacterStatusSnapshot,
) -> ProactiveDecision:
    """Pure eligibility check enforcing toggle, genuine reason, DND, cap, sleep, and backoff."""
    unanswered = int(state.get("consecutive_unanswered", 0))
    base_cd = int(config.get("base_cooldown_minutes", 120))
    daily_limit = int(config.get("daily_limit", 3))
    effective_cd = compute_backoff_cooldown_minutes(base_cd, unanswered)

    today_str = local_now.date().isoformat()
    daily_sent = (
        int(state.get("daily_sent_count", 0)) if state.get("daily_date") == today_str else 0
    )

    def _deny(block_reason: str, next_eligible_at: datetime | None = None) -> ProactiveDecision:
        return ProactiveDecision(
            allowed=False,
            block_reason=block_reason,
            effective_cooldown_minutes=effective_cd,
            consecutive_unanswered=unanswered,
            daily_sent_count=daily_sent,
            daily_limit=daily_limit,
            next_eligible_at=next_eligible_at,
        )

    clean_reason = reason.strip()
    if clean_reason not in VALID_PROACTIVE_REASONS:
        return _deny("non_companion_reason")
    if not detail.strip():
        return _deny("missing_reason_detail")
    if not bool(config.get("enabled", True)):
        return _deny("character_disabled")
    if clean_reason not in set(config.get("allowed_reasons", VALID_PROACTIVE_REASONS)):
        return _deny("reason_disabled")
    if unanswered >= MAX_CONSECUTIVE_UNANSWERED:
        return _deny("auto_silenced_unanswered")
    if is_in_dnd_window(
        local_now, str(config.get("dnd_start", "23:00")), str(config.get("dnd_end", "08:00"))
    ):
        return _deny("dnd_window")
    if status_snapshot.is_sleeping:
        return _deny("character_sleeping")
    if daily_sent >= daily_limit:
        return _deny("daily_limit_reached")

    last_sent = _parse_iso_datetime(state.get("last_proactive_at"))
    if last_sent is not None:
        now_utc = local_now.astimezone(timezone.utc)
        next_eligible = last_sent.astimezone(timezone.utc) + timedelta(minutes=effective_cd)
        if now_utc < next_eligible:
            return _deny("cooldown_backoff", next_eligible_at=next_eligible)

    return ProactiveDecision(
        allowed=True,
        block_reason=None,
        effective_cooldown_minutes=effective_cd,
        consecutive_unanswered=unanswered,
        daily_sent_count=daily_sent,
        daily_limit=daily_limit,
        next_eligible_at=None,
    )


def build_proactive_prompt(
    persona: CharacterPersona,
    *,
    reason: str,
    detail: str,
    status_snapshot: CharacterStatusSnapshot,
    recent_history: list[dict[str, str]],
) -> list[dict[str, str]]:
    """Build a concise prompt for a light, non-intrusive proactive companion ping."""
    habits = "\n".join(f"- {habit}" for habit in persona.habits)
    reason_label = _REASON_LABELS.get(reason, reason)
    system = (
        f"你是{persona.display_name}（{persona.english_name}），正在手机上随手给指挥官发一条轻松的主动消息。\n\n"
        f"人物关系：{persona.relationship}\n"
        f"说话底色：{persona.voice}\n"
        f"说话习惯：\n{habits}\n\n"
        f"{format_schedule_prompt_note(status_snapshot)}\n"
        f"本次冒泡由头（{reason_label}）：{detail.strip()}\n\n"
        "规则：\n"
        "- 只发 1 到 2 条短气泡（用 <bubble>...</bubble> 或 // 分隔），轻松自然，不催促、不当强提醒闹钟。\n"
        "- 如果觉得这个由头现在没必要打扰指挥官，直接输出 SKIP。\n"
        "- 禁止动作旁白、Markdown 列表和客服腔。"
    )
    messages: list[dict[str, str]] = [{"role": "system", "content": system}]
    for item in recent_history:
        messages.append({"role": item["role"], "content": item["content"]})
    messages.append(
        {
            "role": "user",
            "content": f"[系统触发·{reason_label}] {detail.strip()}。请顺手发 1~2 条轻陪伴短气泡，或输出 SKIP。",
        }
    )
    return messages


class ProactiveEngine:
    """Evaluates proactive rules, generates light companion pings, and pushes via ntfy ledger."""

    def __init__(
        self,
        *,
        store: JuusStore,
        gateway: AsyncModelGateway,
        schedule_engine: ScheduleEngine,
        dispatcher: DeliveryDispatcher,
        event_hub: EventHub,
        personas: Mapping[str, CharacterPersona] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.gateway = gateway
        self.schedule = schedule_engine
        self.dispatcher = dispatcher
        self.events = event_hub
        self.personas = dict(personas or PERSONA_BY_ID)
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def inspect_character(
        self, character_id: str, *, now: datetime | None = None
    ) -> dict[str, Any]:
        config = self.store.get_proactive_config(character_id)
        state = self.store.get_proactive_state(character_id)
        current = now or self._clock()
        snapshot = self.schedule.snapshot(character_id, current, was_addressed=False)

        unanswered = int(state["consecutive_unanswered"])
        effective_cd = compute_backoff_cooldown_minutes(
            int(config["base_cooldown_minutes"]), unanswered
        )
        last_sent = _parse_iso_datetime(state.get("last_proactive_at"))
        next_eligible_at = (
            (last_sent.astimezone(timezone.utc) + timedelta(minutes=effective_cd)).isoformat()
            if last_sent is not None
            else None
        )
        return {
            "character_id": character_id,
            "config": config,
            "state": state,
            "schedule": snapshot.to_dict(),
            "effective_cooldown_minutes": effective_cd,
            "is_silenced": unanswered >= MAX_CONSECUTIVE_UNANSWERED,
            "next_eligible_at": next_eligible_at,
        }

    async def trigger(
        self,
        trigger: ProactiveTrigger,
        *,
        now: datetime | None = None,
    ) -> ProactiveRunResult:
        persona = self.personas.get(trigger.character_id)
        if persona is None:
            raise NotFoundError(f"unknown character: {trigger.character_id}")

        conversation_id = trigger.conversation_id or f"dm:{persona.id}"
        conv = self.store.get_conversation(conversation_id)
        if conv is None:
            raise NotFoundError(f"unknown conversation: {conversation_id}")
        if persona.id not in conv["character_ids"]:
            raise StoreError(f"{persona.id} is not a member of {conversation_id}")

        config = self.store.get_proactive_config(persona.id)
        state = self.store.get_proactive_state(persona.id)
        current = now or self._clock()
        local_now = self.schedule.to_local(current)
        snapshot = self.schedule.snapshot(persona.id, current, was_addressed=False)

        decision = evaluate_proactive_eligibility(
            config=config,
            state=state,
            reason=trigger.reason,
            detail=trigger.detail,
            local_now=local_now,
            status_snapshot=snapshot,
        )
        if not decision.allowed:
            return ProactiveRunResult(
                status="blocked",
                character_id=persona.id,
                conversation_id=conversation_id,
                reason=trigger.reason,
                decision=decision,
            )

        recent = self.store.get_recent_messages(conversation_id, limit=8)
        prompt_history = [
            {"role": str(msg["role"]), "content": str(msg["content"])} for msg in recent
        ]
        prompt_messages = build_proactive_prompt(
            persona,
            reason=trigger.reason,
            detail=trigger.detail,
            status_snapshot=snapshot,
            recent_history=prompt_history,
        )

        cfg = self.store.get_settings()
        policy = BubblePolicy(
            max_chars=int(cfg.get("max_bubble_chars", 40)),
            max_bubbles=min(2, int(cfg.get("max_bubbles", 4))),
            typing_ms_per_char=float(cfg.get("typing_ms_per_char", 35.0)),
        )
        raw_reply = await self.gateway.complete(
            messages=prompt_messages,
            metadata={
                "conversation_id": conversation_id,
                "conversation_kind": conv["kind"],
                "speaker_id": persona.id,
                "origin": f"proactive:{trigger.reason}",
            },
            max_tokens=policy.max_tokens,
        )
        shaped = shape_reply(raw_reply, policy=policy, allow_skip=True)
        if shaped.skipped or not shaped.bubbles:
            return ProactiveRunResult(
                status="skipped",
                character_id=persona.id,
                conversation_id=conversation_id,
                reason=trigger.reason,
                decision=decision,
            )

        turn_id = f"proactive:{uuid.uuid4().hex[:12]}"
        now_iso = current.astimezone(timezone.utc).isoformat()
        emitted: list[dict[str, Any]] = []
        for idx, bubble in enumerate(shaped.bubbles):
            persisted = self.store.append_message(
                conversation_id=conversation_id,
                sender_type="character",
                sender_id=persona.id,
                role="assistant",
                turn_id=turn_id,
                bubble_index=idx,
                kind=bubble.kind,
                content=bubble.text,
                media_id=bubble.media_id,
                typing_delay_ms=bubble.typing_delay_ms,
                created_at=now_iso,
                increment_unread=True,
            )
            emitted.append(persisted)
            self.events.publish(
                "bubble",
                {
                    "conversation_id": conversation_id,
                    "turn_id": turn_id,
                    "character_id": persona.id,
                    "display_name": persona.display_name,
                    "bubble_index": idx,
                    "typing_delay_ms": bubble.typing_delay_ms,
                    "message": persisted,
                    "proactive_reason": trigger.reason,
                },
            )

        self.store.record_proactive_sent(
            persona.id,
            local_date=local_now.date().isoformat(),
            sent_at=now_iso,
            silence_threshold=MAX_CONSECUTIVE_UNANSWERED,
        )
        deliveries, push_result = await self.dispatcher.dispatch_messages(
            device_id=trigger.device_id,
            conversation_id=conversation_id,
            message_ids=[msg["id"] for msg in emitted],
            character_id=persona.id,
            character_name=persona.display_name,
            reason=f"proactive:{trigger.reason}",
        )
        self.events.publish(
            "proactive_message",
            {
                "conversation_id": conversation_id,
                "turn_id": turn_id,
                "character_id": persona.id,
                "reason": trigger.reason,
                "message_ids": [msg["id"] for msg in emitted],
                "delivery_ids": [d["id"] for d in deliveries],
            },
        )
        return ProactiveRunResult(
            status="sent",
            character_id=persona.id,
            conversation_id=conversation_id,
            reason=trigger.reason,
            decision=decision,
            messages=emitted,
            deliveries=deliveries,
            push_result=push_result,
        )
