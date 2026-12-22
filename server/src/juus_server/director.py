"""Zero-LLM rule-based group chat director, anti-repetition filter, and prompt prefix cache.

Design inspired by OpenFish (MIT):
- Pure deterministic rule scoring decides who speaks and in what order (zero extra LLM calls).
- Decaying budget caps character-to-character follow-ups (at most 3 speaker steps per turn).
- Group-chat anti-noise filter drops cliché filler ("同意楼上", "+1", "总结一下", etc.)
  and colliding bubbles whose similarity with recent group replies is >= 0.55.
- Independent per-character prompt prefix cache preserves stable system prefixes in group
  conversations while injecting lightweight inter-character relationships and schedule notes
  only in the dynamic tail.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from typing import Any

from .bubbles import ShapedBubble
from .personas import CharacterPersona
from .schedule import CharacterStatusSnapshot, ScheduleEngine, format_schedule_prompt_note


@dataclass(frozen=True, slots=True)
class CharacterDirectorTraits:
    """Rule-scoring traits for one character in group conversations."""

    chattiness: float  # 0.0 (very quiet) .. 1.0 (very talkative)
    topic_keywords: tuple[str, ...]


DEFAULT_DIRECTOR_TRAITS: dict[str, CharacterDirectorTraits] = {
    "belfast": CharacterDirectorTraits(
        chattiness=0.62,
        topic_keywords=(
            "茶",
            "红茶",
            "晚饭",
            "早饭",
            "吃饭",
            "休息",
            "熬夜",
            "照顾",
            "整理",
            "天气",
            "早安",
            "晚安",
            "汤",
            "点心",
        ),
    ),
    "enterprise": CharacterDirectorTraits(
        chattiness=0.50,
        topic_keywords=(
            "演习",
            "出击",
            "任务",
            "咖啡",
            "晚风",
            "加班",
            "收尾",
            "出海",
            "天气",
            "挂机",
            "战果",
            "活动",
        ),
    ),
    "ulrich": CharacterDirectorTraits(
        chattiness=0.34,
        topic_keywords=(
            "音乐",
            "唱片",
            "黑胶",
            "夜色",
            "熬夜",
            "失眠",
            "黑咖啡",
            "安静",
            "摇滚",
            "睡",
            "深夜",
            "发呆",
        ),
    ),
    "kearsarge": CharacterDirectorTraits(
        chattiness=0.48,
        topic_keywords=(
            "数据",
            "记录",
            "效率",
            "计划",
            "挂机",
            "算法",
            "bug",
            "代码",
            "时间",
            "逻辑",
            "分析",
            "排期",
            "统计",
        ),
    ),
    "moskva": CharacterDirectorTraits(
        chattiness=0.68,
        topic_keywords=(
            "雪",
            "冷",
            "热茶",
            "夜宵",
            "局势",
            "框架",
            "方案",
            "外卖",
            "值班",
            "统筹",
            "风",
            "暖",
        ),
    ),
}

_FALLBACK_TRAITS = CharacterDirectorTraits(chattiness=0.50, topic_keywords=())


@dataclass(frozen=True, slots=True)
class CharacterRelationship:
    """Lightweight synthetic inter-character relationship record."""

    char_a: str
    char_b: str
    warmth: float = 0.5  # 0.0 .. 1.0
    banter: float = 0.3  # 0.0 .. 1.0
    shared_memes: tuple[str, ...] = ()
    interaction_count: int = 0

    @property
    def pair_key(self) -> str:
        return canonical_pair_key(self.char_a, self.char_b)


def canonical_pair_key(char_a: str, char_b: str) -> str:
    """Order-independent canonical key for a pair of characters."""
    first, second = sorted((char_a.strip(), char_b.strip()))
    return f"{first}::{second}"


DEFAULT_RELATIONSHIPS: tuple[CharacterRelationship, ...] = (
    CharacterRelationship(
        char_a="belfast",
        char_b="enterprise",
        warmth=0.72,
        banter=0.32,
        shared_memes=("按时吃饭督导", "红茶换黑咖啡"),
    ),
    CharacterRelationship(
        char_a="belfast",
        char_b="ulrich",
        warmth=0.58,
        banter=0.52,
        shared_memes=("深夜端茶劝睡", "红茶和黑咖啡之争"),
    ),
    CharacterRelationship(
        char_a="belfast",
        char_b="kearsarge",
        warmth=0.64,
        banter=0.28,
        shared_memes=("精准计时休息", "作息记录表"),
    ),
    CharacterRelationship(
        char_a="belfast",
        char_b="moskva",
        warmth=0.68,
        banter=0.46,
        shared_memes=("热茶续杯", "轮流盯着指挥官早睡"),
    ),
    CharacterRelationship(
        char_a="enterprise",
        char_b="ulrich",
        warmth=0.60,
        banter=0.48,
        shared_memes=("比谁更省字", "夜风配咖啡"),
    ),
    CharacterRelationship(
        char_a="enterprise",
        char_b="kearsarge",
        warmth=0.74,
        banter=0.34,
        shared_memes=("白鹰值班交接", "冷静派搭档"),
    ),
    CharacterRelationship(
        char_a="enterprise",
        char_b="moskva",
        warmth=0.66,
        banter=0.44,
        shared_memes=("大局托底", "演习复盘互损"),
    ),
    CharacterRelationship(
        char_a="kearsarge",
        char_b="ulrich",
        warmth=0.55,
        banter=0.40,
        shared_memes=("深夜静音频道", "直球吐槽"),
    ),
    CharacterRelationship(
        char_a="moskva",
        char_b="ulrich",
        warmth=0.62,
        banter=0.56,
        shared_memes=("冷面互损", "深夜夜宵党"),
    ),
    CharacterRelationship(
        char_a="kearsarge",
        char_b="moskva",
        warmth=0.64,
        banter=0.42,
        shared_memes=("拆解框架与兜底", "精准排班"),
    ),
)


# ---------------------------------------------------------------------------
# Anti-AI-group-chat filler & similarity filter
# ---------------------------------------------------------------------------

_NON_WORD_RE = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)
_EXACT_GROUP_FILLERS: frozenset[str] = frozenset(
    {
        "+1",
        "＋1",
        "同上",
        "同意",
        "赞同",
        "附议",
        "确实",
        "没错",
        "有道理",
        "同感",
        "同意楼上",
        "赞同楼上",
        "楼上说得对",
        "楼上说的对",
        "上面说得对",
        "说得对",
        "说的对",
        "总结一下",
        "来总结一下",
        "简单总结一下",
        "我来总结一下",
        "综上所述",
        "总而言之",
        "我也是",
        "一样",
        "顶一下",
        "帮顶",
        "agreed",
        "iagree",
        "same",
        "samehere",
        "plusone",
        "metoo",
    }
)
_GROUP_FILLER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*[+＋]\s*1+[！!。.~～\s]*$"),
    re.compile(
        r"^\s*(?:我(?:也)?(?:很|非常|完全)?)?(?:同意|赞同|附议|支持)"
        r"(?:楼上|上面|前面|大家|各位)?(?:说的|说得对|的看法|的观点|的意见)?[。！!.~～\s]*$"
    ),
    re.compile(
        r"^\s*(?:楼上|上面|前面|大家)(?:说的|说得)(?:太|很|挺|都)?(?:对|有道理|不错)(?:了)?[。！!.~～\s]*$"
    ),
    re.compile(
        r"^\s*(?:简单|来|我来|最后)?总结一下(?:大家|刚才|上面|前面)?(?:的话|说的|的讨论|要点)?[:：。！!.~～\s]*$"
    ),
    re.compile(
        r"^\s*(?:综上所述|总而言之)[，,：:\s]*(?:大家|上面|前面)?[^。！？!?]{0,10}[。！!\s]*$"
    ),
)


def _normalize_for_similarity(text: str) -> str:
    lowered = text.strip().lower()
    return _NON_WORD_RE.sub("", lowered)


def is_group_filler(text: str) -> bool:
    """Return True if a group bubble is empty AI cliché filler (+1 / 同意楼上 / 总结一下)."""
    stripped = text.strip()
    if not stripped:
        return True
    compact = stripped.lower().replace(" ", "")
    if compact in _EXACT_GROUP_FILLERS:
        return True
    normalized = _normalize_for_similarity(stripped)
    if normalized in _EXACT_GROUP_FILLERS:
        return True
    return any(pattern.match(stripped) for pattern in _GROUP_FILLER_PATTERNS)


def _char_bigrams(text: str) -> list[str]:
    if len(text) < 2:
        return [text] if text else []
    return [text[idx : idx + 2] for idx in range(len(text) - 1)]


def compute_text_similarity(text_a: str, text_b: str) -> float:
    """Compute [0.0, 1.0] similarity robust to Chinese/English short-bubble collisions."""
    na = _normalize_for_similarity(text_a)
    nb = _normalize_for_similarity(text_b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if len(na) <= 2 or len(nb) <= 2:
        return SequenceMatcher(None, na, nb).ratio()

    bigrams_a = _char_bigrams(na)
    bigrams_b = _char_bigrams(nb)
    counts_a: dict[str, int] = {}
    for gram in bigrams_a:
        counts_a[gram] = counts_a.get(gram, 0) + 1
    overlap = 0
    for gram in bigrams_b:
        remaining = counts_a.get(gram, 0)
        if remaining > 0:
            overlap += 1
            counts_a[gram] = remaining - 1
    dice = (2.0 * overlap) / (len(bigrams_a) + len(bigrams_b))
    seq_ratio = SequenceMatcher(None, na, nb).ratio()
    return max(dice, seq_ratio)


@dataclass(frozen=True, slots=True)
class DroppedBubble:
    text: str
    reason: str  # "group_filler" | "duplicate_similarity"
    similarity: float = 0.0
    matched_text: str | None = None


@dataclass(frozen=True, slots=True)
class BubbleFilterResult:
    kept: tuple[ShapedBubble, ...]
    dropped: tuple[DroppedBubble, ...]


def filter_group_bubbles(
    bubbles: Sequence[ShapedBubble],
    recent_group_texts: Sequence[str],
    *,
    similarity_threshold: float = 0.55,
) -> BubbleFilterResult:
    """Filter out AI group filler and bubbles colliding (>= threshold) with recent replies."""
    kept: list[ShapedBubble] = []
    dropped: list[DroppedBubble] = []
    seen_texts = [text for text in recent_group_texts if text and text.strip()]

    for bubble in bubbles:
        if bubble.kind != "text":
            kept.append(bubble)
            continue
        if is_group_filler(bubble.text):
            dropped.append(DroppedBubble(text=bubble.text, reason="group_filler"))
            continue

        max_sim = 0.0
        matched: str | None = None
        for prior in seen_texts:
            sim = compute_text_similarity(bubble.text, prior)
            if sim > max_sim:
                max_sim = sim
                matched = prior
        if max_sim >= similarity_threshold:
            dropped.append(
                DroppedBubble(
                    text=bubble.text,
                    reason="duplicate_similarity",
                    similarity=round(max_sim, 4),
                    matched_text=matched,
                )
            )
            continue

        kept.append(bubble)
        seen_texts.append(bubble.text)

    return BubbleFilterResult(kept=tuple(kept), dropped=tuple(dropped))


# ---------------------------------------------------------------------------
# Independent per-character prompt prefix cache for group chats
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PromptPrefixEntry:
    conversation_id: str
    character_id: str
    cache_key: str
    prefix_messages: tuple[dict[str, str], ...]


class GroupPromptPrefixCache:
    """Maintains an independent, immutable prompt prefix per (group, character)."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], PromptPrefixEntry] = {}
        self.hits: int = 0
        self.misses: int = 0

    @staticmethod
    def _compute_cache_key(
        persona: CharacterPersona,
        group_title: str,
        member_roster: Sequence[tuple[str, str]],
    ) -> str:
        payload = "|".join(
            [
                persona.id,
                persona.display_name,
                persona.english_name,
                persona.relationship,
                persona.voice,
                ";".join(persona.habits),
                group_title,
                ",".join(f"{cid}:{name}" for cid, name in sorted(member_roster)),
            ]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]

    def get_or_build(
        self,
        *,
        conversation_id: str,
        persona: CharacterPersona,
        group_title: str,
        member_personas: Sequence[CharacterPersona],
    ) -> PromptPrefixEntry:
        roster = [(member.id, member.display_name) for member in member_personas]
        cache_key = self._compute_cache_key(persona, group_title, roster)
        slot = (conversation_id, persona.id)
        existing = self._entries.get(slot)
        if existing is not None and existing.cache_key == cache_key:
            self.hits += 1
            return existing

        self.misses += 1
        habits = "\n".join(f"- {habit}" for habit in persona.habits)
        others = (
            "、".join(member.display_name for member in member_personas if member.id != persona.id)
            or "其他成员"
        )
        system = (
            f"你是{persona.display_name}（{persona.english_name}），正在小群「{group_title}」里"
            f"和指挥官以及{others}聊天。\n\n"
            f"人物关系：{persona.relationship}\n"
            f"说话底色：{persona.voice}\n"
            f"说话习惯：\n{habits}\n\n"
            "群聊规则：\n"
            "- 只以你自己的口吻接话，不要在句首加自己的名字前缀，也不要替别人发言。\n"
            "- 只输出 1 到 3 条短气泡（用 <bubble>...</bubble> 包裹或 // 分隔），每条简短自然。\n"
            "- 不要复读楼上刚说过的话，不要只回“+1”“同意楼上”或总结发言。\n"
            "- 如果觉得这轮没有必要插话，只输出 SKIP。\n"
            "- 禁止动作旁白、Markdown 列表和客服腔。"
        )
        prefix_messages = ({"role": "system", "content": system},)
        entry = PromptPrefixEntry(
            conversation_id=conversation_id,
            character_id=persona.id,
            cache_key=cache_key,
            prefix_messages=prefix_messages,
        )
        self._entries[slot] = entry
        return entry

    def invalidate_conversation(self, conversation_id: str) -> None:
        stale = [key for key in self._entries if key[0] == conversation_id]
        for key in stale:
            self._entries.pop(key, None)

    def stats(self) -> dict[str, int]:
        return {
            "entries": len(self._entries),
            "hits": self.hits,
            "misses": self.misses,
        }


def format_relationship_context(
    speaker_id: str,
    member_personas: Sequence[CharacterPersona],
    relationships: Mapping[str, CharacterRelationship],
) -> str:
    """Render concise relationship cues between ``speaker_id`` and other group members."""
    lines: list[str] = []
    for other in member_personas:
        if other.id == speaker_id:
            continue
        rel = relationships.get(canonical_pair_key(speaker_id, other.id))
        if rel is None:
            continue
        warmth_label = "熟络" if rel.warmth >= 0.65 else ("平稳" if rel.warmth >= 0.45 else "偏淡")
        banter_label = (
            "常互损打趣" if rel.banter >= 0.5 else ("偶尔调侃" if rel.banter >= 0.35 else "偏礼貌")
        )
        meme_note = f"，共同梗：{'、'.join(rel.shared_memes[:3])}" if rel.shared_memes else ""
        lines.append(f"- 与{other.display_name}：{warmth_label}，{banter_label}{meme_note}")
    if not lines:
        return ""
    return "群内熟人关系参考（自然流露即可，不要生硬报梗）：\n" + "\n".join(lines)


# ---------------------------------------------------------------------------
# Rule-based Group Director
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DirectorConfig:
    max_steps_per_turn: int = 3
    initial_threshold: float = 8.0
    follow_up_base_threshold: float = 18.0
    budget_decay: float = 0.55
    min_budget: float = 0.25
    similarity_threshold: float = 0.55
    seed_salt: str = "juus-director-v0.5"

    def __post_init__(self) -> None:
        if not 1 <= self.max_steps_per_turn <= 3:
            raise ValueError("max_steps_per_turn must be between 1 and 3")
        if not 0.0 < self.budget_decay < 1.0:
            raise ValueError("budget_decay must be strictly between 0 and 1")
        if not 0.0 < self.similarity_threshold <= 1.0:
            raise ValueError("similarity_threshold must be in (0, 1]")


@dataclass(frozen=True, slots=True)
class CandidateScore:
    character_id: str
    score: float
    effective_score: float
    addressed_directly: bool
    explicitly_mentioned: bool
    is_sleeping: bool
    reasons: tuple[str, ...]
    status_snapshot: CharacterStatusSnapshot


@dataclass(frozen=True, slots=True)
class SpeakerDecision:
    speaker: CharacterPersona | None
    step: int
    budget: float
    was_addressed: bool
    status_snapshot: CharacterStatusSnapshot | None
    stop_reason: str | None = None
    scores: tuple[CandidateScore, ...] = ()


@dataclass(slots=True)
class GroupTurnState:
    """Mutable per-turn state tracked across the up-to-3 speaker steps of one group turn."""

    conversation_id: str
    turn_seed: str
    explicit_mention_ids: list[str]
    served_explicit_ids: set[str] = field(default_factory=set)
    spoken_ids: list[str] = field(default_factory=list)
    step: int = 0
    budget: float = 1.0
    last_speaker_id: str | None = None
    last_speaker_text: str = ""
    last_step_emitted: bool = True


def _alias_matches_plain(text: str, alias: str) -> bool:
    clean = alias.strip().lower()
    if not clean:
        return False
    lowered = text.lower()
    if clean.isascii():
        return bool(re.search(rf"(?<![a-z0-9_]){re.escape(clean)}(?![a-z0-9_])", lowered))
    return clean in lowered


def _alias_matches_at(text: str, alias: str) -> bool:
    clean = alias.strip().lower()
    if not clean:
        return False
    lowered = text.lower()
    pattern = rf"@{re.escape(clean)}(?=\s|$|[，。！？,.!?:：；;、])"
    return bool(re.search(pattern, lowered))


def extract_explicit_mentions(
    member_personas: Sequence[CharacterPersona],
    pending_messages: Sequence[Mapping[str, Any]],
    explicit_mentions: Sequence[str],
) -> list[str]:
    """Extract ordered, deduplicated character IDs explicitly @mentioned in a user batch."""
    by_id = {persona.id: persona for persona in member_personas}
    ordered: list[str] = []

    def _add(cid: str) -> None:
        if cid in by_id and cid not in ordered:
            ordered.append(cid)

    for raw in explicit_mentions:
        _add(str(raw).strip().lower())

    combined = "\n".join(str(msg.get("content", "")) for msg in pending_messages)
    if "@" in combined:
        # Preserve textual mention order so "@胡滕 @奇尔沙治" speaks in that order.
        matches: list[tuple[int, str]] = []
        lowered = combined.lower()
        for persona in member_personas:
            best_pos: int | None = None
            for alias in persona.aliases:
                pattern = rf"@{re.escape(alias.lower())}(?=\s|$|[，。！？,.!?:：；;、])"
                found = re.search(pattern, lowered)
                if found is not None and (best_pos is None or found.start() < best_pos):
                    best_pos = found.start()
            if best_pos is not None:
                matches.append((best_pos, persona.id))
        for _, cid in sorted(matches, key=lambda item: item[0]):
            _add(cid)

    return ordered


def _deterministic_jitter(
    seed_salt: str,
    conversation_id: str,
    turn_seed: str,
    step: int,
    character_id: str,
) -> float:
    digest = hashlib.sha256(
        f"{seed_salt}:{conversation_id}:{turn_seed}:{step}:{character_id}".encode("utf-8")
    ).digest()
    raw = int.from_bytes(digest[:8], "big")
    return (raw / float(1 << 64)) * 10.0


class RuleBasedGroupDirector:
    """Zero-LLM rule-based group director with decay budget, anti-repetition, and prefix cache."""

    def __init__(
        self,
        *,
        config: DirectorConfig | None = None,
        schedule_engine: ScheduleEngine | None = None,
        traits: Mapping[str, CharacterDirectorTraits] | None = None,
        prefix_cache: GroupPromptPrefixCache | None = None,
    ) -> None:
        self.config = config or DirectorConfig()
        self.schedule = schedule_engine or ScheduleEngine()
        self.traits = dict(DEFAULT_DIRECTOR_TRAITS)
        if traits:
            self.traits.update(traits)
        self.prefix_cache = prefix_cache or GroupPromptPrefixCache()

    def start_turn(
        self,
        *,
        conversation_id: str,
        member_personas: Sequence[CharacterPersona],
        pending_messages: Sequence[Mapping[str, Any]],
        explicit_mentions: Sequence[str],
        turn_seed: str | None = None,
    ) -> GroupTurnState:
        explicit_ids = extract_explicit_mentions(
            member_personas, pending_messages, explicit_mentions
        )
        seed = turn_seed or (
            str(pending_messages[-1].get("id", "turn")) if pending_messages else "turn"
        )
        return GroupTurnState(
            conversation_id=conversation_id,
            turn_seed=seed,
            explicit_mention_ids=explicit_ids,
        )

    def score_candidates(
        self,
        *,
        state: GroupTurnState,
        member_personas: Sequence[CharacterPersona],
        recent_messages: Sequence[Mapping[str, Any]],
        pending_messages: Sequence[Mapping[str, Any]],
        relationships: Mapping[str, CharacterRelationship],
        now: datetime,
        budget: float,
    ) -> list[CandidateScore]:
        """Compute deterministic rule scores for every eligible member in this step."""
        is_follow_up = state.step > 0
        trigger_text = (
            state.last_speaker_text
            if is_follow_up and state.last_speaker_text
            else "\n".join(str(msg.get("content", "")) for msg in pending_messages)
        )
        user_text = "\n".join(str(msg.get("content", "")) for msg in pending_messages)

        # Reply target lookup from pending user messages (applies to step 0).
        reply_target_ids: set[str] = set()
        if not is_follow_up:
            msg_by_id = {str(msg.get("id", "")): msg for msg in recent_messages}
            for pending in pending_messages:
                reply_id = pending.get("reply_to_message_id")
                if reply_id and reply_id in msg_by_id:
                    target = msg_by_id[reply_id]
                    if target.get("sender_type") == "character":
                        reply_target_ids.add(str(target.get("sender_id", "")))

        # Recent character speakers for recency cooldown (most recent first).
        recent_char_speakers: list[str] = [
            str(msg.get("sender_id", ""))
            for msg in recent_messages
            if msg.get("sender_type") == "character"
        ]
        recent_char_speakers.extend(state.spoken_ids)
        recent_char_speakers.reverse()

        scored: list[CandidateScore] = []
        for persona in member_personas:
            if is_follow_up and persona.id in state.spoken_ids:
                continue

            reasons: list[str] = []
            score = 0.0
            explicitly_mentioned = (
                not is_follow_up and persona.id in state.explicit_mention_ids
            ) or any(_alias_matches_at(trigger_text, alias) for alias in persona.aliases)
            named_plain = not explicitly_mentioned and any(
                _alias_matches_plain(trigger_text, alias) for alias in persona.aliases
            )
            is_reply_target = not is_follow_up and persona.id in reply_target_ids
            addressed_directly = explicitly_mentioned or named_plain or is_reply_target

            if explicitly_mentioned:
                score += 100.0
                reasons.append("at_mention:+100")
            if is_reply_target:
                score += 60.0
                reasons.append("reply_target:+60")
            if named_plain:
                score += 45.0
                reasons.append("named:+45")

            char_traits = self.traits.get(persona.id, _FALLBACK_TRAITS)
            combined_topic_text = f"{trigger_text}\n{user_text}".lower()
            topic_hits = sum(
                1 for kw in char_traits.topic_keywords if kw.lower() in combined_topic_text
            )
            if topic_hits > 0:
                topic_bonus = min(28.0, topic_hits * 12.0)
                score += topic_bonus
                reasons.append(f"topic({topic_hits}):+{topic_bonus:.1f}")

            chattiness_bonus = round(char_traits.chattiness * 18.0, 2)
            score += chattiness_bonus
            reasons.append(f"chattiness:+{chattiness_bonus:.1f}")

            snapshot = self.schedule.snapshot(persona.id, now, was_addressed=addressed_directly)
            if snapshot.is_sleeping:
                if addressed_directly:
                    score -= 5.0
                    reasons.append("sleeping_woken:-5")
                else:
                    score -= 80.0
                    reasons.append("sleeping:-80")
            elif snapshot.is_busy and not addressed_directly:
                score -= 12.0
                reasons.append("busy:-12")

            # Recent-speaker cooldown promotes natural rotation across members.
            if persona.id in recent_char_speakers[:3]:
                distance = recent_char_speakers[:3].index(persona.id)
                cooldown_penalty = (22.0, 10.0, 4.0)[distance]
                score -= cooldown_penalty
                reasons.append(f"cooldown({distance}):-{cooldown_penalty:.0f}")

            # Lightweight inter-character relationship lift on character-to-character follow-up.
            if is_follow_up and state.last_speaker_id and state.last_speaker_id != persona.id:
                rel = relationships.get(canonical_pair_key(state.last_speaker_id, persona.id))
                if rel is not None:
                    rel_bonus = round(rel.warmth * 8.0 + rel.banter * 8.0, 2)
                    score += rel_bonus
                    reasons.append(f"relationship:+{rel_bonus:.1f}")
                    if any(meme in combined_topic_text for meme in rel.shared_memes):
                        score += 8.0
                        reasons.append("shared_meme:+8")

            jitter = round(
                _deterministic_jitter(
                    self.config.seed_salt,
                    state.conversation_id,
                    state.turn_seed,
                    state.step,
                    persona.id,
                ),
                2,
            )
            score += jitter
            reasons.append(f"jitter:+{jitter:.2f}")

            effective = score * budget if is_follow_up else score
            scored.append(
                CandidateScore(
                    character_id=persona.id,
                    score=round(score, 2),
                    effective_score=round(effective, 2),
                    addressed_directly=addressed_directly,
                    explicitly_mentioned=explicitly_mentioned,
                    is_sleeping=snapshot.is_sleeping,
                    reasons=tuple(reasons),
                    status_snapshot=snapshot,
                )
            )

        scored.sort(key=lambda item: (-item.effective_score, item.character_id))
        return scored

    def next_speaker(
        self,
        *,
        state: GroupTurnState,
        member_personas: Sequence[CharacterPersona],
        recent_messages: Sequence[Mapping[str, Any]],
        pending_messages: Sequence[Mapping[str, Any]],
        relationships: Mapping[str, CharacterRelationship],
        now: datetime,
    ) -> SpeakerDecision:
        """Select the next speaker for the group turn or return None to terminate the turn."""
        if not member_personas:
            return SpeakerDecision(
                speaker=None,
                step=state.step,
                budget=state.budget,
                was_addressed=False,
                status_snapshot=None,
                stop_reason="no_members",
            )
        if state.step >= self.config.max_steps_per_turn:
            return SpeakerDecision(
                speaker=None,
                step=state.step,
                budget=state.budget,
                was_addressed=False,
                status_snapshot=None,
                stop_reason="max_steps_reached",
            )

        by_id = {persona.id: persona for persona in member_personas}

        # Serve explicit @mentions from the user's message first in their original order.
        unserved_explicit = [
            cid
            for cid in state.explicit_mention_ids
            if cid in by_id and cid not in state.served_explicit_ids
        ]
        if unserved_explicit:
            chosen_id = unserved_explicit[0]
            state.served_explicit_ids.add(chosen_id)
            snapshot = self.schedule.snapshot(chosen_id, now, was_addressed=True)
            return SpeakerDecision(
                speaker=by_id[chosen_id],
                step=state.step,
                budget=state.budget,
                was_addressed=True,
                status_snapshot=snapshot,
            )

        # If the user explicitly addressed 2+ specific members, do not let unmentioned
        # members barge in after all explicit targets have had their turn.
        if len(state.explicit_mention_ids) >= 2 and state.step > 0:
            return SpeakerDecision(
                speaker=None,
                step=state.step,
                budget=state.budget,
                was_addressed=False,
                status_snapshot=None,
                stop_reason="explicit_mentions_completed",
            )

        # Follow-up steps require the previous speaker to have actually emitted a bubble.
        if state.step > 0:
            if not state.last_step_emitted:
                return SpeakerDecision(
                    speaker=None,
                    step=state.step,
                    budget=state.budget,
                    was_addressed=False,
                    status_snapshot=None,
                    stop_reason="previous_speaker_skipped",
                )
            next_budget = round(state.budget * self.config.budget_decay, 4)
            if next_budget < self.config.min_budget:
                return SpeakerDecision(
                    speaker=None,
                    step=state.step,
                    budget=next_budget,
                    was_addressed=False,
                    status_snapshot=None,
                    stop_reason="budget_exhausted",
                )
            state.budget = next_budget

        candidates = self.score_candidates(
            state=state,
            member_personas=member_personas,
            recent_messages=recent_messages,
            pending_messages=pending_messages,
            relationships=relationships,
            now=now,
            budget=state.budget,
        )
        if not candidates:
            return SpeakerDecision(
                speaker=None,
                step=state.step,
                budget=state.budget,
                was_addressed=False,
                status_snapshot=None,
                stop_reason="no_remaining_candidates",
            )

        threshold = (
            self.config.follow_up_base_threshold
            if state.step > 0
            else self.config.initial_threshold
        )
        top = candidates[0]
        if top.effective_score < threshold:
            return SpeakerDecision(
                speaker=None,
                step=state.step,
                budget=state.budget,
                was_addressed=False,
                status_snapshot=None,
                stop_reason="below_threshold",
                scores=tuple(candidates),
            )

        return SpeakerDecision(
            speaker=by_id[top.character_id],
            step=state.step,
            budget=state.budget,
            was_addressed=top.addressed_directly,
            status_snapshot=top.status_snapshot,
            scores=tuple(candidates),
        )

    def record_step_outcome(
        self,
        state: GroupTurnState,
        *,
        speaker_id: str,
        emitted_texts: Sequence[str],
    ) -> None:
        state.spoken_ids.append(speaker_id)
        state.step += 1
        if emitted_texts:
            state.last_speaker_id = speaker_id
            state.last_speaker_text = " ".join(emitted_texts)
            state.last_step_emitted = True
        else:
            state.last_step_emitted = False

    def build_group_messages(
        self,
        *,
        conversation_id: str,
        group_title: str,
        speaker: CharacterPersona,
        member_personas: Sequence[CharacterPersona],
        history: Sequence[Mapping[str, str]],
        pending_user_texts: Sequence[str],
        relationships: Mapping[str, CharacterRelationship],
        status_snapshot: CharacterStatusSnapshot | None = None,
        memory_note: str | None = None,
    ) -> list[dict[str, str]]:
        """Build group prompt preserving an immutable per-character cached prefix."""
        prefix_entry = self.prefix_cache.get_or_build(
            conversation_id=conversation_id,
            persona=speaker,
            group_title=group_title,
            member_personas=member_personas,
        )
        messages: list[dict[str, str]] = [dict(msg) for msg in prefix_entry.prefix_messages]

        dynamic_notes: list[str] = []
        if status_snapshot is not None:
            dynamic_notes.append(format_schedule_prompt_note(status_snapshot))
        rel_note = format_relationship_context(speaker.id, member_personas, relationships)
        if rel_note:
            dynamic_notes.append(rel_note)
        if memory_note and memory_note.strip():
            dynamic_notes.append(memory_note.strip())
        if dynamic_notes:
            messages.append({"role": "system", "content": "\n\n".join(dynamic_notes)})

        for item in history:
            messages.append({"role": item["role"], "content": item["content"]})

        merged_user = "\n".join(text.strip() for text in pending_user_texts if text.strip())
        if merged_user:
            messages.append({"role": "user", "content": f"指挥官：{merged_user}"})

        messages.append(
            {
                "role": "system",
                "content": (
                    f"现在轮到你（{speaker.display_name}）看情况接话："
                    "发 1~3 条自然短气泡，避免复读楼上或水话，觉得没必要插话就直接输出 SKIP。"
                ),
            }
        )
        return messages

    # Compatibility helper for callers expecting a single-shot speaker list.
    def select_speakers(
        self,
        *,
        conversation: Mapping[str, Any],
        member_personas: Sequence[CharacterPersona],
        recent_messages: Sequence[Mapping[str, Any]],
        pending_messages: Sequence[Mapping[str, Any]],
        explicit_mentions: Sequence[str],
        relationships: Mapping[str, CharacterRelationship] | None = None,
        now: datetime | None = None,
    ) -> list[CharacterPersona]:
        """Single-shot preview of who would speak first (compat with GroupSpeakerSelector)."""
        current = now or datetime.now(self.schedule.tz)
        state = self.start_turn(
            conversation_id=str(conversation.get("id", "grp:preview")),
            member_personas=member_personas,
            pending_messages=pending_messages,
            explicit_mentions=explicit_mentions,
        )
        decision = self.next_speaker(
            state=state,
            member_personas=member_personas,
            recent_messages=recent_messages,
            pending_messages=pending_messages,
            relationships=relationships or {},
            now=current,
        )
        return [decision.speaker] if decision.speaker is not None else []
