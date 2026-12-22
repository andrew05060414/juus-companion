"""Debounced turn coordinator, mid-generation barge-in, group selector, and SSE event hub."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

from .azurpilot import (
    AzurPilotMcpCallError,
    AzurPilotPermissionError,
    AzurPilotSecurityGate,
    build_secretary_tool_prompt_note,
    extract_tool_calls,
)
from .bubbles import BubblePolicy, shape_reply
from .director import RuleBasedGroupDirector, filter_group_bubbles
from .game_status import NOT_ON_DUTY_NOTE, GameStatusReader
from .gateway import AsyncModelGateway, GatewayError
from .memory import ReadOnlyMemoryProvider
from .personas import PERSONA_BY_ID, CharacterPersona, build_direct_prompt, build_group_prompt
from .privacy import filter_memories_for_context, format_memory_prompt_note
from .schedule import ScheduleEngine, format_schedule_prompt_note
from .store import DEFAULT_USER_ID, JuusStore, NotFoundError

logger = logging.getLogger(__name__)


def format_sse_event(event_name: str, payload: Mapping[str, Any]) -> str:
    """Serialize one server-sent event frame."""
    encoded = json.dumps(payload, ensure_ascii=False)
    return f"event: {event_name}\ndata: {encoded}\n\n"


class EventHub:
    """In-process pub/sub hub for conversation-scoped and global SSE streams."""

    def __init__(self, *, max_queue_size: int = 256) -> None:
        self._max_queue_size = max_queue_size
        self._conversation_subs: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._global_subs: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self, conversation_id: str | None = None) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._max_queue_size)
        if conversation_id is None:
            self._global_subs.add(queue)
        else:
            self._conversation_subs.setdefault(conversation_id, set()).add(queue)
        return queue

    def unsubscribe(
        self, queue: asyncio.Queue[dict[str, Any]], conversation_id: str | None = None
    ) -> None:
        if conversation_id is None:
            self._global_subs.discard(queue)
            return
        bucket = self._conversation_subs.get(conversation_id)
        if bucket is not None:
            bucket.discard(queue)
            if not bucket:
                self._conversation_subs.pop(conversation_id, None)

    def publish(self, event_name: str, payload: Mapping[str, Any]) -> None:
        frame = {"event": event_name, "data": dict(payload)}
        conv_id = str(payload.get("conversation_id", ""))
        targets = list(self._global_subs)
        if conv_id and conv_id in self._conversation_subs:
            targets.extend(self._conversation_subs[conv_id])
        for queue in targets:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(frame)
            except asyncio.QueueFull:
                pass

    async def iter_sse(
        self,
        conversation_id: str | None = None,
        *,
        heartbeat_seconds: float = 15.0,
    ) -> AsyncIterator[str]:
        queue = self.subscribe(conversation_id)
        try:
            yield ": connected\n\n"
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=heartbeat_seconds)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield format_sse_event(item["event"], item["data"])
        finally:
            self.unsubscribe(queue, conversation_id)


class GroupSpeakerSelector(Protocol):
    """Pluggable speaker selection interface (replaced by rule-based director in Stage 2)."""

    def select_speakers(
        self,
        *,
        conversation: Mapping[str, Any],
        member_personas: Sequence[CharacterPersona],
        recent_messages: Sequence[Mapping[str, Any]],
        pending_messages: Sequence[Mapping[str, Any]],
        explicit_mentions: Sequence[str],
    ) -> list[CharacterPersona]:
        """Choose 1..N characters in speaking order for this user turn."""


class SimpleGroupSpeakerSelector:
    """Deterministic Stage-1 group selector supporting @mentions, reply targets, and rotation."""

    def __init__(self, *, max_speakers: int = 2) -> None:
        self.max_speakers = max(1, max_speakers)

    def select_speakers(
        self,
        *,
        conversation: Mapping[str, Any],
        member_personas: Sequence[CharacterPersona],
        recent_messages: Sequence[Mapping[str, Any]],
        pending_messages: Sequence[Mapping[str, Any]],
        explicit_mentions: Sequence[str],
    ) -> list[CharacterPersona]:
        del conversation
        if not member_personas:
            return []
        by_id = {persona.id: persona for persona in member_personas}
        selected: list[CharacterPersona] = []

        def _add(persona: CharacterPersona | None) -> None:
            if persona is not None and persona not in selected:
                selected.append(persona)

        # 1. Explicit mention IDs from payload.
        for mention_id in explicit_mentions:
            _add(by_id.get(mention_id.strip().lower()))

        # 2. Inline @mentions in pending user texts.
        combined_text = "\n".join(str(msg.get("content", "")) for msg in pending_messages)
        if "@" in combined_text:
            lowered = combined_text.lower()
            for persona in member_personas:
                for alias in persona.aliases:
                    pattern = rf"@{re.escape(alias.lower())}(?=\s|$|[，。！？,.!?:：])"
                    if re.search(pattern, lowered):
                        _add(persona)
                        break

        if selected:
            return selected[: max(self.max_speakers, 3)]

        # 3. Direct reply target if replying to one member's message.
        msg_by_id = {str(msg.get("id", "")): msg for msg in recent_messages}
        for pending in pending_messages:
            reply_id = pending.get("reply_to_message_id")
            if reply_id and reply_id in msg_by_id:
                target = msg_by_id[reply_id]
                if target.get("sender_type") == "character":
                    _add(by_id.get(str(target.get("sender_id", ""))))

        # 4. Rotate toward members who spoke least recently.
        last_seq: dict[str, int] = {persona.id: -1 for persona in member_personas}
        for msg in recent_messages:
            if msg.get("sender_type") == "character":
                cid = str(msg.get("sender_id", ""))
                if cid in last_seq:
                    last_seq[cid] = max(last_seq[cid], int(msg.get("seq", 0)))
        ordered = sorted(
            member_personas,
            key=lambda persona: (last_seq[persona.id], persona.sort_order),
        )
        for persona in ordered:
            if len(selected) >= min(self.max_speakers, len(member_personas)):
                break
            _add(persona)
        return selected


@dataclass(slots=True)
class TurnOutcome:
    turn_id: str
    status: str  # "completed" | "skipped" | "cancelled" | "error"
    assistant_messages: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


def _make_set_event() -> asyncio.Event:
    event = asyncio.Event()
    event.set()
    return event


@dataclass(slots=True)
class _ConversationRuntime:
    pending_messages: list[dict[str, Any]] = field(default_factory=list)
    pending_mentions: list[str] = field(default_factory=list)
    debounce_task: asyncio.Task[None] | None = None
    generation_task: asyncio.Task[None] | None = None
    generation_seq: int = 0
    active_turn_id: str | None = None
    active_user_message_ids: list[str] = field(default_factory=list)
    idle_event: asyncio.Event = field(default_factory=_make_set_event)
    last_outcome: TurnOutcome | None = None


class ChatEngine:
    """Coordinates SQLite persistence, debounced message aggregation, barge-in, and SSE."""

    def __init__(
        self,
        *,
        store: JuusStore,
        gateway: AsyncModelGateway,
        personas: Mapping[str, CharacterPersona] | None = None,
        speaker_selector: GroupSpeakerSelector | None = None,
        director: RuleBasedGroupDirector | None = None,
        schedule_engine: ScheduleEngine | None = None,
        event_hub: EventHub | None = None,
        game_status: GameStatusReader | None = None,
        azurpilot_gate: AzurPilotSecurityGate | None = None,
        memory_provider: ReadOnlyMemoryProvider | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.game_status = game_status
        self.azurpilot_gate = azurpilot_gate
        self.memory_provider = memory_provider
        self.gateway = gateway
        self.personas = dict(personas or PERSONA_BY_ID)
        self.schedule = schedule_engine or ScheduleEngine()
        self.director = director or RuleBasedGroupDirector(schedule_engine=self.schedule)
        self._custom_speaker_selector = speaker_selector
        self.speaker_selector: GroupSpeakerSelector = speaker_selector or self.director
        self.events = event_hub or EventHub()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._runtimes: dict[str, _ConversationRuntime] = {}

    async def _build_memory_note(
        self,
        *,
        conversation_id: str,
        conversation_kind: str,
        character_id: str,
        query: str,
    ) -> str | None:
        if self.memory_provider is None or not self.memory_provider.configured:
            return None
        try:
            items = await self.memory_provider.fetch_recent_memories(
                conversation_id=conversation_id,
                conversation_kind=conversation_kind,
                character_id=character_id,
                query=query,
                limit=8,
            )
        except Exception:
            logger.warning(
                "Read-only memory provider failed; continuing without memory note", exc_info=True
            )
            return None
        filtered = filter_memories_for_context(
            items,
            conversation_kind=conversation_kind,
            conversation_id=conversation_id,
        )
        return format_memory_prompt_note(
            filtered.allowed,
            is_group=(conversation_kind == "group"),
        )

    async def _resolve_model_tool_calls(
        self,
        *,
        raw_reply: str,
        conversation: Mapping[str, Any],
        speaker: CharacterPersona,
        prompt_messages: list[dict[str, str]],
        metadata: Mapping[str, str],
        max_tokens: int,
    ) -> str:
        cleaned, calls = extract_tool_calls(raw_reply)
        if not calls:
            return raw_reply

        # Group chats or unconfigured AzurPilot never execute any tool directive.
        if self.azurpilot_gate is None or conversation["kind"] != "direct":
            return cleaned or "SKIP"

        working_messages = list(prompt_messages)
        current_reply = raw_reply
        for _step in range(2):
            cleaned, calls = extract_tool_calls(current_reply)
            if not calls:
                return current_reply
            call = calls[0]
            try:
                decision = await self.azurpilot_gate.invoke(
                    conversation_id=str(conversation["id"]),
                    character_id=speaker.id,
                    tool_name=str(call["tool"]),
                    arguments=call["arguments"],
                    reason=str(call.get("reason") or ""),
                )
            except AzurPilotPermissionError as exc:
                if cleaned:
                    return cleaned
                if exc.code == "l2_locked":
                    return (
                        "<bubble>高危设备接管功能现在默认锁着呢。</bubble>"
                        "<bubble>需要排障的话先去设置里开启排障模式，再让我发确认卡片吧。</bubble>"
                    )
                if exc.code == "scope_denied":
                    return "<bubble>挂机调度只有当班秘书舰在单聊里才能操作，这边动不了哦。</bubble>"
                return "<bubble>这个操作不在允许的港区工具清单里，我不能执行。</bubble>"
            except AzurPilotMcpCallError:
                return cleaned or "<bubble>刚刚连挂机程序没成功，先确认下那边开着没有吧。</bubble>"

            if decision.status == "pending_approval":
                if cleaned:
                    return cleaned
                tier_label = "高危二次确认" if decision.tier == "L2" else "操作确认"
                return (
                    f"<bubble>我已经把{tier_label}卡片发出来了。</bubble>"
                    "<bubble>你核对没问题点同意，我再真正执行。</bubble>"
                )

            # L0 read-only result: feed back into one concise follow-up turn.
            serialized = json.dumps(decision.result or {}, ensure_ascii=False)[:1500]
            working_messages.append({"role": "assistant", "content": cleaned or "我先去查一下。"})
            working_messages.append(
                {
                    "role": "system",
                    "content": (
                        f"【L0 只读查询结果：{decision.tool_name}】\n{serialized}\n"
                        "请根据以上真实结果用自然短气泡回复指挥官，不要再输出 <tool_call>。"
                    ),
                }
            )
            current_reply = await self.gateway.complete(
                messages=working_messages,
                metadata={**metadata, "tool_followup": decision.tool_name},
                max_tokens=max_tokens,
            )

        final_cleaned, _ = extract_tool_calls(current_reply)
        return final_cleaned or current_reply

    def _runtime(self, conversation_id: str) -> _ConversationRuntime:
        runtime = self._runtimes.get(conversation_id)
        if runtime is None:
            runtime = _ConversationRuntime()
            self._runtimes[conversation_id] = runtime
        return runtime

    def current_policy(self) -> BubblePolicy:
        cfg = self.store.get_settings()
        return BubblePolicy(
            max_chars=int(cfg.get("max_bubble_chars", 40)),
            max_bubbles=int(cfg.get("max_bubbles", 4)),
            typing_ms_per_char=float(cfg.get("typing_ms_per_char", 35.0)),
        )

    def current_debounce_ms(self) -> int:
        cfg = self.store.get_settings()
        return max(0, int(cfg.get("debounce_ms", 1200)))

    async def enqueue_user_message(
        self,
        *,
        conversation_id: str,
        content: str,
        reply_to_message_id: str | None = None,
        mentions: Sequence[str] = (),
        debounce_ms_override: int | None = None,
    ) -> dict[str, Any]:
        """Persist a user message immediately and schedule/reset the debounced reply turn."""
        text = content.strip()
        if not text:
            raise ValueError("message content cannot be empty")
        conv = self.store.get_conversation(conversation_id)
        if conv is None:
            raise NotFoundError(f"unknown conversation: {conversation_id}")

        user_turn_id = f"user:{uuid.uuid4().hex[:12]}"
        user_msg = self.store.append_message(
            conversation_id=conversation_id,
            sender_type="user",
            sender_id=DEFAULT_USER_ID,
            role="user",
            turn_id=user_turn_id,
            content=text,
            reply_to_message_id=reply_to_message_id,
            increment_unread=False,
        )
        # Commander replied: reset unanswered proactive backoff for characters in this chat.
        self.store.record_user_reply_for_proactive(
            conv["character_ids"], replied_at=user_msg["created_at"]
        )
        self.events.publish(
            "user_message",
            {"conversation_id": conversation_id, "message": user_msg},
        )

        runtime = self._runtime(conversation_id)
        runtime.idle_event.clear()
        runtime.pending_messages.append(user_msg)
        for item in mentions:
            clean = str(item).strip()
            if clean and clean not in runtime.pending_mentions:
                runtime.pending_mentions.append(clean)

        # Mid-generation barge-in: cancel any in-flight generation so all pending user
        # messages can be merged into one fresh reply after the silence window.
        if runtime.generation_task is not None and not runtime.generation_task.done():
            cancelled_turn = runtime.active_turn_id
            cancelled_user_ids = list(runtime.active_user_message_ids)
            runtime.generation_seq += 1
            runtime.generation_task.cancel()
            runtime.generation_task = None
            runtime.active_turn_id = None
            runtime.active_user_message_ids.clear()
            self.events.publish(
                "typing",
                {
                    "conversation_id": conversation_id,
                    "is_typing": False,
                    "turn_id": cancelled_turn,
                    "user_message_ids": cancelled_user_ids,
                },
            )
            self.events.publish(
                "turn_cancelled",
                {
                    "conversation_id": conversation_id,
                    "turn_id": cancelled_turn,
                    "user_message_ids": cancelled_user_ids,
                    "reason": "user_barge_in",
                },
            )

        if runtime.debounce_task is not None and not runtime.debounce_task.done():
            runtime.debounce_task.cancel()

        delay_ms = (
            self.current_debounce_ms()
            if debounce_ms_override is None
            else max(0, int(debounce_ms_override))
        )
        runtime.generation_seq += 1
        scheduled_seq = runtime.generation_seq
        runtime.debounce_task = asyncio.create_task(
            self._debounce_then_generate(conversation_id, scheduled_seq, delay_ms),
            name=f"juus-debounce-{conversation_id}",
        )
        return user_msg

    async def wait_until_idle(
        self, conversation_id: str, *, timeout: float = 30.0
    ) -> TurnOutcome | None:
        runtime = self._runtime(conversation_id)
        await asyncio.wait_for(runtime.idle_event.wait(), timeout=timeout)
        return runtime.last_outcome

    async def send_and_wait(
        self,
        *,
        conversation_id: str,
        content: str,
        reply_to_message_id: str | None = None,
        mentions: Sequence[str] = (),
        debounce_ms_override: int | None = None,
        timeout: float = 30.0,
    ) -> tuple[dict[str, Any], TurnOutcome | None]:
        user_msg = await self.enqueue_user_message(
            conversation_id=conversation_id,
            content=content,
            reply_to_message_id=reply_to_message_id,
            mentions=mentions,
            debounce_ms_override=debounce_ms_override,
        )
        outcome = await self.wait_until_idle(conversation_id, timeout=timeout)
        return user_msg, outcome

    async def _debounce_then_generate(
        self, conversation_id: str, scheduled_seq: int, delay_ms: int
    ) -> None:
        runtime = self._runtime(conversation_id)
        try:
            if delay_ms > 0:
                await asyncio.sleep(delay_ms / 1000.0)
        except asyncio.CancelledError:
            return

        if runtime.generation_seq != scheduled_seq:
            return
        runtime.debounce_task = None
        runtime.generation_task = asyncio.create_task(
            self._run_generation(conversation_id, scheduled_seq),
            name=f"juus-generate-{conversation_id}",
        )

    async def _run_generation(self, conversation_id: str, my_seq: int) -> None:
        runtime = self._runtime(conversation_id)
        turn_id = f"turn:{uuid.uuid4().hex[:12]}"
        runtime.active_turn_id = turn_id
        batch = list(runtime.pending_messages)
        explicit_mentions = list(runtime.pending_mentions)
        if not batch:
            runtime.active_turn_id = None
            runtime.generation_task = None
            runtime.idle_event.set()
            return

        batch_ids = [msg["id"] for msg in batch]
        runtime.active_user_message_ids = list(batch_ids)
        batch_texts = [msg["content"] for msg in batch]
        first_seq = int(batch[0]["seq"])
        emitted_messages: list[dict[str, Any]] = []
        committed_batch = False
        current_speaker_id: str | None = None

        try:
            conv = self.store.get_conversation(conversation_id)
            if conv is None:
                raise NotFoundError(f"unknown conversation: {conversation_id}")

            # 1. Mark user batch as read and broadcast SSE `read` event.
            marked_ids = self.store.mark_messages_read(
                conversation_id, message_ids=batch_ids, role_filter="user"
            )
            self.events.publish(
                "read",
                {
                    "conversation_id": conversation_id,
                    "turn_id": turn_id,
                    "user_message_ids": batch_ids,
                    "message_ids": marked_ids or batch_ids,
                },
            )

            # 2. Resolve speaker(s) for direct or group chat.
            member_personas = [
                self.personas[cid] for cid in conv["character_ids"] if cid in self.personas
            ]
            recent_history = self.store.get_recent_messages(
                conversation_id, limit=24, before_seq=first_seq
            )
            policy = self.current_policy()
            secretary_id = self.store.get_secretary_state()["character_id"]
            member_names = [persona.display_name for persona in member_personas]
            now = self._clock()
            same_turn_history: list[dict[str, str]] = []

            if conv["kind"] == "group" and self._custom_speaker_selector is None:
                relationships = self.store.get_relationship_map()
                turn_state = self.director.start_turn(
                    conversation_id=conversation_id,
                    member_personas=member_personas,
                    pending_messages=batch,
                    explicit_mentions=explicit_mentions,
                    turn_seed=str(batch[-1]["id"]),
                )
                recent_group_texts = [
                    str(msg["content"])
                    for msg in recent_history[-8:]
                    if msg.get("sender_type") == "character" and str(msg.get("content", "")).strip()
                ]
                previous_emitted_speaker_id: str | None = None

                while True:
                    if runtime.generation_seq != my_seq:
                        raise asyncio.CancelledError

                    decision = self.director.next_speaker(
                        state=turn_state,
                        member_personas=member_personas,
                        recent_messages=recent_history,
                        pending_messages=batch,
                        relationships=relationships,
                        now=now,
                    )
                    if decision.speaker is None:
                        break

                    speaker = decision.speaker
                    current_speaker_id = speaker.id
                    self.events.publish(
                        "typing",
                        {
                            "conversation_id": conversation_id,
                            "turn_id": turn_id,
                            "user_message_ids": batch_ids,
                            "character_id": speaker.id,
                            "display_name": speaker.display_name,
                            "is_typing": True,
                        },
                    )

                    prompt_history = self._format_history_for_prompt(
                        recent_history,
                        is_group=True,
                        speaker_id=speaker.id,
                    )
                    prompt_history.extend(same_turn_history)
                    group_memory_note = await self._build_memory_note(
                        conversation_id=conversation_id,
                        conversation_kind="group",
                        character_id=speaker.id,
                        query=" ".join(batch_texts),
                    )
                    prompt_messages = self.director.build_group_messages(
                        conversation_id=conversation_id,
                        group_title=conv["title"],
                        speaker=speaker,
                        member_personas=member_personas,
                        history=prompt_history,
                        pending_user_texts=batch_texts,
                        relationships=relationships,
                        status_snapshot=decision.status_snapshot,
                        memory_note=group_memory_note,
                    )

                    raw_reply = await self.gateway.complete(
                        messages=prompt_messages,
                        metadata={
                            "conversation_id": conversation_id,
                            "conversation_kind": "group",
                            "speaker_id": speaker.id,
                            "turn_id": turn_id,
                            "director_step": str(decision.step),
                        },
                        max_tokens=policy.max_tokens,
                    )
                    if runtime.generation_seq != my_seq:
                        raise asyncio.CancelledError

                    raw_reply, _ = extract_tool_calls(raw_reply)
                    if not raw_reply:
                        raw_reply = "SKIP"

                    shaped = shape_reply(raw_reply, policy=policy, allow_skip=True)
                    if shaped.skipped:
                        self.events.publish(
                            "typing",
                            {
                                "conversation_id": conversation_id,
                                "turn_id": turn_id,
                                "user_message_ids": batch_ids,
                                "character_id": speaker.id,
                                "display_name": speaker.display_name,
                                "is_typing": False,
                            },
                        )
                        self.director.record_step_outcome(
                            turn_state, speaker_id=speaker.id, emitted_texts=()
                        )
                        continue

                    if shaped.needs_retry:
                        raise GatewayError("model returned no usable bubble after de-AI shaping")

                    filtered = filter_group_bubbles(
                        shaped.bubbles,
                        recent_group_texts,
                        similarity_threshold=self.director.config.similarity_threshold,
                    )
                    if not filtered.kept:
                        self.events.publish(
                            "typing",
                            {
                                "conversation_id": conversation_id,
                                "turn_id": turn_id,
                                "user_message_ids": batch_ids,
                                "character_id": speaker.id,
                                "display_name": speaker.display_name,
                                "is_typing": False,
                            },
                        )
                        self.director.record_step_outcome(
                            turn_state, speaker_id=speaker.id, emitted_texts=()
                        )
                        continue

                    if not committed_batch:
                        consumed_set = set(batch_ids)
                        runtime.pending_messages = [
                            msg for msg in runtime.pending_messages if msg["id"] not in consumed_set
                        ]
                        runtime.pending_mentions.clear()
                        committed_batch = True

                    speaker_texts: list[str] = []
                    for bubble_idx, bubble in enumerate(filtered.kept):
                        if bubble.typing_delay_ms > 0:
                            await asyncio.sleep(bubble.typing_delay_ms / 1000.0)
                        if runtime.generation_seq != my_seq:
                            raise asyncio.CancelledError

                        persisted = self.store.append_message(
                            conversation_id=conversation_id,
                            sender_type="character",
                            sender_id=speaker.id,
                            role="assistant",
                            turn_id=turn_id,
                            bubble_index=bubble_idx,
                            kind=bubble.kind,
                            content=bubble.text,
                            media_id=bubble.media_id,
                            typing_delay_ms=bubble.typing_delay_ms,
                            increment_unread=True,
                        )
                        emitted_messages.append(persisted)
                        speaker_texts.append(bubble.text)
                        recent_group_texts.append(bubble.text)
                        self.events.publish(
                            "bubble",
                            {
                                "conversation_id": conversation_id,
                                "turn_id": turn_id,
                                "user_message_ids": batch_ids,
                                "character_id": speaker.id,
                                "display_name": speaker.display_name,
                                "bubble_index": bubble_idx,
                                "typing_delay_ms": bubble.typing_delay_ms,
                                "message": persisted,
                                "warnings": [w.code for w in shaped.warnings],
                            },
                        )

                    self.events.publish(
                        "typing",
                        {
                            "conversation_id": conversation_id,
                            "turn_id": turn_id,
                            "user_message_ids": batch_ids,
                            "character_id": speaker.id,
                            "display_name": speaker.display_name,
                            "is_typing": False,
                        },
                    )
                    if previous_emitted_speaker_id and previous_emitted_speaker_id != speaker.id:
                        self.store.record_character_interaction(
                            previous_emitted_speaker_id, speaker.id
                        )
                        relationships = self.store.get_relationship_map()
                    previous_emitted_speaker_id = speaker.id
                    same_turn_history.append(
                        {
                            "role": "user",
                            "content": f"{speaker.display_name}：{' '.join(speaker_texts)}",
                        }
                    )
                    self.director.record_step_outcome(
                        turn_state, speaker_id=speaker.id, emitted_texts=speaker_texts
                    )
            else:
                if conv["kind"] == "direct":
                    speakers = member_personas[:1]
                else:
                    speakers = self.speaker_selector.select_speakers(
                        conversation=conv,
                        member_personas=member_personas,
                        recent_messages=recent_history,
                        pending_messages=batch,
                        explicit_mentions=explicit_mentions,
                    )

                if not speakers:
                    raise RuntimeError("no active character assigned to conversation")

                for speaker in speakers:
                    if runtime.generation_seq != my_seq:
                        raise asyncio.CancelledError

                    current_speaker_id = speaker.id
                    self.events.publish(
                        "typing",
                        {
                            "conversation_id": conversation_id,
                            "turn_id": turn_id,
                            "user_message_ids": batch_ids,
                            "character_id": speaker.id,
                            "display_name": speaker.display_name,
                            "is_typing": True,
                        },
                    )

                    prompt_history = self._format_history_for_prompt(
                        recent_history,
                        is_group=conv["kind"] == "group",
                        speaker_id=speaker.id,
                    )
                    prompt_history.extend(same_turn_history)

                    if conv["kind"] == "direct":
                        status_snapshot = self.schedule.snapshot(
                            speaker.id, now, was_addressed=True
                        )
                        status_note = format_schedule_prompt_note(status_snapshot)
                        if self.game_status is not None:
                            game_note = (
                                await self.game_status.note()
                                if speaker.id == secretary_id
                                else NOT_ON_DUTY_NOTE
                            )
                            status_note = f"{status_note}\n\n{game_note}"
                        elif self.azurpilot_gate is not None:
                            game_note = (
                                await self.azurpilot_gate.get_context_note()
                                if speaker.id == secretary_id
                                else NOT_ON_DUTY_NOTE
                            )
                            status_note = f"{status_note}\n\n{game_note}"
                        if self.azurpilot_gate is not None and speaker.id == secretary_id:
                            tool_note = build_secretary_tool_prompt_note(
                                troubleshooting_mode=self.azurpilot_gate.is_troubleshooting_enabled()
                            )
                            status_note = f"{status_note}\n\n{tool_note}"
                        direct_memory_note = await self._build_memory_note(
                            conversation_id=conversation_id,
                            conversation_kind="direct",
                            character_id=speaker.id,
                            query=" ".join(batch_texts),
                        )
                        if direct_memory_note:
                            status_note = f"{status_note}\n\n{direct_memory_note}"
                        prompt_messages = build_direct_prompt(
                            speaker,
                            history=prompt_history,
                            pending_user_texts=batch_texts,
                            is_secretary=(speaker.id == secretary_id),
                            status_note=status_note,
                        )
                    else:
                        group_memory_note = await self._build_memory_note(
                            conversation_id=conversation_id,
                            conversation_kind="group",
                            character_id=speaker.id,
                            query=" ".join(batch_texts),
                        )
                        prompt_messages = build_group_prompt(
                            speaker,
                            group_title=conv["title"],
                            member_names=member_names,
                            history=prompt_history,
                            pending_user_texts=batch_texts,
                            memory_note=group_memory_note,
                        )

                    turn_metadata = {
                        "conversation_id": conversation_id,
                        "conversation_kind": conv["kind"],
                        "speaker_id": speaker.id,
                        "turn_id": turn_id,
                    }
                    raw_reply = await self.gateway.complete(
                        messages=prompt_messages,
                        metadata=turn_metadata,
                        max_tokens=policy.max_tokens,
                    )

                    if runtime.generation_seq != my_seq:
                        raise asyncio.CancelledError

                    raw_reply = await self._resolve_model_tool_calls(
                        raw_reply=raw_reply,
                        conversation=conv,
                        speaker=speaker,
                        prompt_messages=prompt_messages,
                        metadata=turn_metadata,
                        max_tokens=policy.max_tokens,
                    )

                    shaped = shape_reply(
                        raw_reply,
                        policy=policy,
                        allow_skip=(conv["kind"] == "group"),
                    )

                    if shaped.skipped:
                        self.events.publish(
                            "typing",
                            {
                                "conversation_id": conversation_id,
                                "turn_id": turn_id,
                                "user_message_ids": batch_ids,
                                "character_id": speaker.id,
                                "display_name": speaker.display_name,
                                "is_typing": False,
                            },
                        )
                        continue

                    if shaped.needs_retry:
                        raise GatewayError("model returned no usable bubble after de-AI shaping")

                    # Consume the pending user batch right before committing the first bubble.
                    if not committed_batch:
                        consumed_set = set(batch_ids)
                        runtime.pending_messages = [
                            msg for msg in runtime.pending_messages if msg["id"] not in consumed_set
                        ]
                        runtime.pending_mentions.clear()
                        committed_batch = True

                    speaker_texts = []
                    for bubble_idx, bubble in enumerate(shaped.bubbles):
                        if bubble.typing_delay_ms > 0:
                            await asyncio.sleep(bubble.typing_delay_ms / 1000.0)
                        if runtime.generation_seq != my_seq:
                            raise asyncio.CancelledError

                        persisted = self.store.append_message(
                            conversation_id=conversation_id,
                            sender_type="character",
                            sender_id=speaker.id,
                            role="assistant",
                            turn_id=turn_id,
                            bubble_index=bubble_idx,
                            kind=bubble.kind,
                            content=bubble.text,
                            media_id=bubble.media_id,
                            typing_delay_ms=bubble.typing_delay_ms,
                            increment_unread=True,
                        )
                        emitted_messages.append(persisted)
                        speaker_texts.append(bubble.text)
                        self.events.publish(
                            "bubble",
                            {
                                "conversation_id": conversation_id,
                                "turn_id": turn_id,
                                "user_message_ids": batch_ids,
                                "character_id": speaker.id,
                                "display_name": speaker.display_name,
                                "bubble_index": bubble_idx,
                                "typing_delay_ms": bubble.typing_delay_ms,
                                "message": persisted,
                                "warnings": [w.code for w in shaped.warnings],
                            },
                        )

                    self.events.publish(
                        "typing",
                        {
                            "conversation_id": conversation_id,
                            "turn_id": turn_id,
                            "user_message_ids": batch_ids,
                            "character_id": speaker.id,
                            "display_name": speaker.display_name,
                            "is_typing": False,
                        },
                    )
                    if conv["kind"] == "group" and speaker_texts:
                        same_turn_history.append(
                            {
                                "role": "user",
                                "content": f"{speaker.display_name}：{' '.join(speaker_texts)}",
                            }
                        )

            # If every group speaker output SKIP, clear the pending batch cleanly.
            if not committed_batch:
                consumed_set = set(batch_ids)
                runtime.pending_messages = [
                    msg for msg in runtime.pending_messages if msg["id"] not in consumed_set
                ]
                runtime.pending_mentions.clear()

            status = "completed" if emitted_messages else "skipped"
            outcome = TurnOutcome(
                turn_id=turn_id,
                status=status,
                assistant_messages=emitted_messages,
            )
            runtime.last_outcome = outcome
            self.events.publish(
                "turn_done",
                {
                    "conversation_id": conversation_id,
                    "turn_id": turn_id,
                    "user_message_ids": batch_ids,
                    "status": status,
                    "message_count": len(emitted_messages),
                },
            )
        except asyncio.CancelledError:
            if runtime.generation_seq == my_seq:
                runtime.last_outcome = TurnOutcome(
                    turn_id=turn_id,
                    status="cancelled",
                    assistant_messages=emitted_messages,
                )
            return
        except Exception as exc:
            # Clear the failed pending batch so future user messages start cleanly.
            if not committed_batch and runtime.generation_seq == my_seq:
                consumed_set = set(batch_ids)
                runtime.pending_messages = [
                    msg for msg in runtime.pending_messages if msg["id"] not in consumed_set
                ]
                runtime.pending_mentions.clear()
            if current_speaker_id is not None:
                self.events.publish(
                    "typing",
                    {
                        "conversation_id": conversation_id,
                        "turn_id": turn_id,
                        "user_message_ids": batch_ids,
                        "character_id": current_speaker_id,
                        "is_typing": False,
                    },
                )
            error_text = str(exc)
            runtime.last_outcome = TurnOutcome(
                turn_id=turn_id,
                status="error",
                assistant_messages=emitted_messages,
                error=error_text,
            )
            self.events.publish(
                "error",
                {
                    "conversation_id": conversation_id,
                    "turn_id": turn_id,
                    "user_message_ids": batch_ids,
                    "code": type(exc).__name__,
                    "message": error_text,
                },
            )
        finally:
            if runtime.generation_seq == my_seq:
                runtime.generation_task = None
                runtime.active_turn_id = None
                runtime.active_user_message_ids.clear()
                if runtime.debounce_task is None and not runtime.pending_messages:
                    runtime.idle_event.set()

    def _format_history_for_prompt(
        self,
        recent_messages: Sequence[Mapping[str, Any]],
        *,
        is_group: bool,
        speaker_id: str,
    ) -> list[dict[str, str]]:
        formatted: list[dict[str, str]] = []
        for msg in recent_messages:
            role = str(msg["role"])
            content = str(msg["content"])
            if not is_group:
                formatted.append({"role": role, "content": content})
                continue
            sender_id = str(msg["sender_id"])
            if msg["sender_type"] == "character" and sender_id == speaker_id:
                formatted.append({"role": "assistant", "content": content})
            elif msg["sender_type"] == "user":
                formatted.append({"role": "user", "content": f"指挥官：{content}"})
            else:
                persona = self.personas.get(sender_id)
                label = persona.display_name if persona else sender_id
                formatted.append({"role": "user", "content": f"{label}：{content}"})
        return formatted

    async def cancel_conversation(self, conversation_id: str) -> None:
        """Cancel any pending debounce or in-flight generation for a conversation."""
        runtime = self._runtimes.get(conversation_id)
        if runtime is None:
            return
        cancelled_turn = runtime.active_turn_id
        cancelled_user_ids = list(
            dict.fromkeys(
                [
                    *runtime.active_user_message_ids,
                    *(msg["id"] for msg in runtime.pending_messages),
                ]
            )
        )
        runtime.generation_seq += 1
        runtime.pending_messages.clear()
        runtime.pending_mentions.clear()
        runtime.active_user_message_ids.clear()
        tasks: list[asyncio.Task[Any]] = []
        if runtime.debounce_task is not None and not runtime.debounce_task.done():
            runtime.debounce_task.cancel()
            tasks.append(runtime.debounce_task)
            runtime.debounce_task = None
        if runtime.generation_task is not None and not runtime.generation_task.done():
            runtime.generation_task.cancel()
            tasks.append(runtime.generation_task)
            runtime.generation_task = None
        runtime.active_turn_id = None
        if cancelled_user_ids:
            self.events.publish(
                "turn_cancelled",
                {
                    "conversation_id": conversation_id,
                    "turn_id": cancelled_turn,
                    "user_message_ids": cancelled_user_ids,
                    "reason": "conversation_cleared",
                },
            )
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        runtime.idle_event.set()

    async def shutdown(self) -> None:
        tasks: list[asyncio.Task[Any]] = []
        for runtime in self._runtimes.values():
            if runtime.debounce_task is not None and not runtime.debounce_task.done():
                runtime.debounce_task.cancel()
                tasks.append(runtime.debounce_task)
            if runtime.generation_task is not None and not runtime.generation_task.done():
                runtime.generation_task.cancel()
                tasks.append(runtime.generation_task)
            runtime.idle_event.set()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.gateway.aclose()
        if self.memory_provider is not None:
            await self.memory_provider.aclose()
