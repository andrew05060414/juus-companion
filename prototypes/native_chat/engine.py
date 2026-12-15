"""Local chat engine for the three-persona native prototype."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

from juus_server.bubbles import BUBBLE_TAG_RE, Bubble, parse_bubbles

from .history import HistoryStore
from .memory import LocalKeywordMemory, MemoryAdapter, MemoryHit, memory_block
from .models import GatewayRouter, ModelProfile
from .personas import PERSONA_BY_ID, PERSONAS, NativePersona
from .prompt import DailyContext, build_messages, build_proactive_messages

_ASTERISK_ACTION = re.compile(r"[*＊][\s\S]{1,160}?[*＊]")
_TEMPLATE_MACRO = re.compile(r"\{\{[^{}\r\n]+\}\}")
_STAGE_LINE = re.compile(r"^\s*(?:旁白|场景|动作|舞台|narration|action)\s*[:：]", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class EngineReply:
    model_id: str
    model_label: str
    bubbles: tuple[Bubble, ...]
    raw_reply: str
    warnings: tuple[str, ...]
    created_at: str
    elapsed_ms: int
    configured: bool
    recalled: tuple[MemoryHit, ...] = ()


@dataclass(frozen=True, slots=True)
class EngineError:
    model_id: str
    model_label: str
    error: str
    configured: bool


def _without_stage_lines(text: str) -> str:
    lines = [line for line in text.splitlines() if not _STAGE_LINE.search(line)]
    return "\n".join(lines).strip()


def _clean_output_segment(text: str) -> str:
    cleaned = _TEMPLATE_MACRO.sub("指挥官", text)
    cleaned = _ASTERISK_ACTION.sub("", cleaned)
    return _without_stage_lines(cleaned)


def clean_model_output(text: str) -> str:
    """Remove stage-play residue inside each bubble or untagged segment."""
    parts: list[str] = []
    position = 0
    for match in BUBBLE_TAG_RE.finditer(text):
        outside = _clean_output_segment(text[position : match.start()])
        if outside:
            parts.append(outside)
        bubble_text = _clean_output_segment(match.group(1))
        if bubble_text:
            parts.append(f"<bubble>{bubble_text}</bubble>")
        position = match.end()
    tail = _clean_output_segment(text[position:])
    if tail:
        parts.append(tail)
    return "\n".join(parts).strip()


HISTORY_WINDOW = 14


def _history_window(
    items: Sequence[Mapping[str, str]], limit: int = HISTORY_WINDOW
) -> tuple[dict[str, str], ...]:
    return tuple({"role": item["role"], "content": item["content"]} for item in items[-limit:])


def _older_than_window(
    items: Sequence[Mapping[str, str]], limit: int = HISTORY_WINDOW
) -> Sequence[Mapping[str, str]]:
    return items[:-limit] if len(items) > limit else ()


def _unanswered_index(items: Sequence[Mapping[str, str]], user_text: str) -> int | None:
    """Index of a trailing copy of ``user_text`` that never got a reply.

    Sending the same text again after a failure is a retry of that message, so
    the model must not see it twice. Proactive messages (``p-`` IDs) that
    arrived after the failed message do not count as a reply to it.
    """
    for index in range(len(items) - 1, -1, -1):
        row = items[index]
        if row["role"] == "assistant" and str(row.get("id", "")).startswith("p-"):
            continue
        if row["role"] == "user" and row["content"] == user_text:
            return index
        return None
    return None


def _answered_turns(
    items: Sequence[Mapping[str, str]], user_text: str
) -> Sequence[Mapping[str, str]]:
    """``items`` without the unanswered copy of ``user_text``, if there is one."""
    index = _unanswered_index(items, user_text)
    if index is None:
        return items
    return [*items[:index], *items[index + 1 :]]


class LocalChatEngine:
    def __init__(
        self,
        *,
        router: GatewayRouter,
        personas: Mapping[str, NativePersona] | None = None,
        context: DailyContext | None = None,
        store: HistoryStore | None = None,
        memory: MemoryAdapter | None = None,
    ) -> None:
        self.router = router
        self.memory = memory if memory is not None else LocalKeywordMemory()
        self.personas = dict(personas or PERSONA_BY_ID)
        self.context = context or DailyContext()
        self._store = store
        # Lanes without a real backend only hold canned demo replies: never mix
        # them with saved history, in either direction.
        self._saved_models = {profile.id for profile in router.profiles if profile.configured}
        self._histories: dict[tuple[str, str], list[dict[str, str]]] = {}
        if store is not None:
            self._histories = {
                lane: rows for lane, rows in store.load().items() if lane[1] in self._saved_models
            }

    def list_personas(self) -> list[dict[str, str]]:
        return [
            {
                "id": persona.id,
                "display_name": persona.display_name,
                "english_name": persona.english_name,
                "faction": persona.faction,
            }
            for persona in PERSONAS
            if persona.id in self.personas
        ]

    def list_models(self) -> list[dict[str, object]]:
        return [
            {
                "id": profile.id,
                "label": profile.label,
                "model_name": profile.model_name,
                "configured": profile.configured,
            }
            for profile in self.router.profiles
        ]

    def history(self, character_id: str, model_id: str) -> list[dict[str, str]]:
        return list(self._histories.get((character_id, model_id), []))

    def send(
        self,
        *,
        character_id: str,
        model_id: str,
        user_text: str,
        include_context: bool = False,
        include_memory: bool = True,
        user_row_id: str | None = None,
        reply_row_id: str | None = None,
    ) -> EngineReply:
        """Send one turn.

        ``user_row_id`` / ``reply_row_id`` give the two rows fixed IDs (used by
        the WeChat bridge, keyed by the WeChat message): if the reply row is
        already saved it is returned without calling the model, and if only
        the user row is saved this call is a retry of it.
        """
        if reply_row_id is not None:
            saved = self._row((character_id, model_id), reply_row_id)
            if saved is not None:
                return self._saved_reply(character_id, model_id, saved)
        return self._send(
            character_id=character_id,
            model_id=model_id,
            user_text=user_text,
            include_context=include_context,
            include_memory=include_memory,
            prompt_history=None,
            older=None,
            user_row_id=user_row_id,
            reply_row_id=reply_row_id,
        )

    def refresh(self) -> None:
        """Reload saved history, e.g. rows another process (the web page) wrote."""
        if self._store is None:
            return
        loaded = {
            lane: rows for lane, rows in self._store.load().items() if lane[1] in self._saved_models
        }
        for lane, rows in self._histories.items():
            if lane[1] not in self._saved_models:
                loaded[lane] = rows
        self._histories = loaded

    def _row(self, lane: tuple[str, str], row_id: str) -> dict[str, str] | None:
        return next((row for row in self._histories.get(lane, []) if row.get("id") == row_id), None)

    def _saved_reply(self, character_id: str, model_id: str, row: dict[str, str]) -> EngineReply:
        profile = self._profile(model_id)
        parsed = parse_bubbles(row["content"])
        return EngineReply(
            model_id=model_id,
            model_label=profile.label,
            bubbles=parsed.bubbles,
            raw_reply=row["content"],
            warnings=(),
            created_at=row["at"],
            elapsed_ms=0,
            configured=profile.configured,
        )

    def _send(
        self,
        *,
        character_id: str,
        model_id: str,
        user_text: str,
        include_context: bool,
        include_memory: bool,
        prompt_history: tuple[dict[str, str], ...] | None,
        older: Sequence[Mapping[str, str]] | None,
        user_row_id: str | None = None,
        reply_row_id: str | None = None,
    ) -> EngineReply:
        """Send one turn and record it in the ``(character_id, model_id)`` lane.

        ``prompt_history`` overrides the history placed in the prompt (used by
        ``compare`` so every model sees one shared snapshot); ``None`` means the
        lane's own history window, which is the single-chat behavior.
        """
        persona = self._persona(character_id)
        profile = self._profile(model_id)
        text = user_text.strip()
        if not text:
            raise ValueError("message cannot be empty")
        key = (character_id, model_id)
        history = self._histories.setdefault(key, [])
        saved_user = self._row(key, user_row_id) if user_row_id is not None else None
        if saved_user is not None:
            # A retry of a message that is already saved under its fixed ID.
            answered = [row for row in history if row is not saved_user]
        else:
            answered = _answered_turns(history, text)
        if prompt_history is None:
            prompt_history = _history_window(answered)
        if older is None:
            older = _older_than_window(answered)
        recalled: tuple[MemoryHit, ...] = ()
        if include_memory and older:
            recalled = self.memory.recall(character_id=persona.id, query=text, older=older)
        prompt = build_messages(
            persona,
            history=prompt_history,
            user_text=text,
            context=self.context if include_context else None,
            memory=memory_block(recalled) if recalled else None,
            memory_sources=[hit.source_id for hit in recalled],
        )
        retry_index = None if user_row_id is not None else _unanswered_index(history, text)
        if saved_user is not None:
            user_row = saved_user
        elif retry_index is not None:
            user_row = history[retry_index]
        else:
            user_row = {
                "role": "user",
                "content": text,
                "id": user_row_id or f"u-{uuid4().hex}",
                "at": self._now(),
            }
            self._record(key, user_row)
        started = time.monotonic()
        raw = self.router.complete(
            model_id,
            messages=prompt.messages,
            metadata={
                "shape": "native-local-prototype",
                "speaker_id": persona.id,
                "origin": "single",
                "model_profile": model_id,
            },
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        cleaned = clean_model_output(raw)
        parsed = parse_bubbles(cleaned)
        if not parsed.bubbles:
            raise RuntimeError("model returned no usable chat bubble after de-tavern cleanup")
        assistant_content = "\n".join(
            f"<bubble>{bubble.text}</bubble>" for bubble in parsed.bubbles
        )
        self._record(
            key,
            {
                "role": "assistant",
                "content": assistant_content,
                "id": reply_row_id or f"a-{uuid4().hex}",
                "at": self._now(),
                "model_id": model_id,
            },
        )
        return EngineReply(
            model_id=model_id,
            model_label=profile.label,
            bubbles=parsed.bubbles,
            raw_reply=raw,
            warnings=tuple(warning.code for warning in parsed.warnings),
            created_at=user_row["at"],
            elapsed_ms=elapsed_ms,
            configured=profile.configured,
            recalled=recalled,
        )

    def compare(
        self,
        *,
        character_id: str,
        user_text: str,
        include_context: bool = False,
        base_model_id: str | None = None,
        include_memory: bool = True,
    ) -> dict[str, EngineReply | EngineError]:
        """Ask every model the same question over one shared history snapshot.

        The snapshot is the history window of ``base_model_id`` (the lane the
        user is looking at); without it, the first configured profile's lane.
        It is taken once before any request starts, so all models receive an
        identical message list and differences come from the model alone. Each
        reply is still recorded in its own lane, as in single chat.
        """
        self._persona(character_id)
        base_id = base_model_id or self.router.profiles[0].id
        self._profile(base_id)
        base_rows = _answered_turns(
            self._histories.get((character_id, base_id), []), user_text.strip()
        )
        snapshot = _history_window(base_rows)
        older = tuple(_older_than_window(base_rows))
        results: dict[str, EngineReply | EngineError] = {}
        with ThreadPoolExecutor(max_workers=len(self.router.profiles)) as executor:
            futures = {
                executor.submit(
                    self._send,
                    character_id=character_id,
                    model_id=profile.id,
                    user_text=user_text,
                    include_context=include_context,
                    include_memory=include_memory,
                    prompt_history=snapshot,
                    older=older,
                ): profile
                for profile in self.router.profiles
            }
            for future in as_completed(futures):
                profile = futures[future]
                try:
                    results[profile.id] = future.result()
                except Exception as exc:
                    results[profile.id] = EngineError(
                        model_id=profile.id,
                        model_label=profile.label,
                        error=str(exc),
                        configured=profile.configured,
                    )
        return results

    def is_saved_lane(self, model_id: str) -> bool:
        return model_id in self._saved_models

    def compose_proactive(
        self, *, character_id: str, model_id: str, trigger_type: str, note: str = ""
    ) -> str:
        """Ask the model to word a proactive message; nothing is recorded here."""
        persona = self._persona(character_id)
        self._profile(model_id)
        prompt = build_proactive_messages(
            persona,
            history=_history_window(self._histories.get((character_id, model_id), [])),
            trigger_type=trigger_type,
            note=note,
        )
        raw = self.router.complete(
            model_id,
            messages=prompt.messages,
            metadata={
                "shape": "native-local-prototype",
                "speaker_id": persona.id,
                "origin": "proactive",
                "trigger_type": trigger_type,
                "model_profile": model_id,
            },
        )
        parsed = parse_bubbles(clean_model_output(raw))
        if not parsed.bubbles:
            raise RuntimeError("model returned no usable chat bubble for a proactive message")
        return "\n".join(f"<bubble>{bubble.text}</bubble>" for bubble in parsed.bubbles)

    def show_saved_row(self, lane: tuple[str, str], row: dict[str, str]) -> None:
        """Add a row that the caller already wrote to the store (or must not save)."""
        lane_rows = self._histories.setdefault(lane, [])
        if not any(item.get("id") == row["id"] for item in lane_rows):
            lane_rows.append(row)

    def _record(self, lane: tuple[str, str], row: dict[str, str]) -> None:
        """Save before showing, so a message on screen is never only in memory."""
        if self._store is not None and lane[1] in self._saved_models:
            self._store.append(lane, row)
        self._histories[lane].append(row)

    def _persona(self, character_id: str) -> NativePersona:
        try:
            return self.personas[character_id]
        except KeyError as exc:
            raise ValueError(f"unknown character: {character_id}") from exc

    def _profile(self, model_id: str) -> ModelProfile:
        for profile in self.router.profiles:
            if profile.id == model_id:
                return profile
        raise ValueError(f"unknown model profile: {model_id}")

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()
