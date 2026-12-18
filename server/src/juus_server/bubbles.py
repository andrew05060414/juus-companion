"""Pure bubble protocol and v0.5 de-AI shaping helpers; stdlib-only, no I/O."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

BubbleKind = Literal["text", "voice", "sticker"]
BUBBLE_TAG_RE = re.compile(r"<bubble\s*>(.*?)</bubble\s*>", re.DOTALL | re.IGNORECASE)
BUBBLE_EDGE_RE = re.compile(r"</?bubble\s*>", re.IGNORECASE)
_MEDIA = re.compile(r"\[(语音|表情)[ \t]*[:：][ \t]*([^\]\r\n]*)\]")
_MEDIA_START = re.compile(r"\[(?:语音|表情)\s*[:：]")

_FENCED_CODE_RE = re.compile(r"```[A-Za-z0-9_+-]*\r?\n[\s\S]*?```")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s)（）]+)\)")
_RAW_URL_RE = re.compile(r"https?://[^\s<>()（）\[\]【】「」『』《》\"'“”‘’，。！？；：、]+")
_SLASH_SPLIT_RE = re.compile(r"(?:^|\s)//(?:\s|$)|\s*//\s*")
_PLACEHOLDER_TOKEN_RE = re.compile(r"\x00(?:CODE|URL)\d+\x00")
_SKIP_RE = re.compile(r"^\s*\[?\s*skip\s*\]?\s*[.。!！]*\s*$", re.IGNORECASE)

_MD_HEADING_RE = re.compile(r"^\s*#{1,6}\s+", re.MULTILINE)
_MD_BLOCKQUOTE_RE = re.compile(r"^\s*>\s?", re.MULTILINE)
_MD_BULLET_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+", re.MULTILINE)
_MD_BOLD_STAR_RE = re.compile(r"\*\*([^\n*]+?)\*\*")
_MD_BOLD_UNDER_RE = re.compile(r"__([^\n_]+?)__")
_MD_STRIKE_RE = re.compile(r"~~([^\n~]+?)~~")
_MD_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")

_STAGE_LINE_RE = re.compile(
    r"^\s*(?:旁白|场景|动作|舞台|心理|narration|action|stage)\s*[:：].*$",
    re.IGNORECASE | re.MULTILINE,
)
_ASTERISK_ACTION_RE = re.compile(r"(?<!\d)[*＊](?![\s*＊])([^*\n＊]{1,160}?)(?<!\s)[*＊](?!\d)")
_MULTILINE_ASTERISK_ACTION_RE = re.compile(r"(?<!\d)[*＊]([^\s*＊][\s\S]{1,160}?\S)[*＊](?!\d)")
_TEMPLATE_USER_MACRO_RE = re.compile(r"\{\{\s*user\s*\}\}", re.IGNORECASE)
_TEMPLATE_OTHER_MACRO_RE = re.compile(r"\{\{[^{}\r\n]+\}\}")

_AI_LEADING_FILLER_RE = re.compile(
    r"^\s*(?:(?:好的|当然可以|没问题|明白了)[，,。！!\s]*)?"
    r"(?:作为一个\s*AI(?:语言模型|助手)?|作为人工智能(?:助手)?|很高兴为您服务|"
    r"非常乐意为您解答|以下(?:是|为您)(?:整理|提供)(?:的)?[^。！？!?\n]{0,16}|"
    r"总而言之|综上所述)[，,。！!：:\s]*",
    re.IGNORECASE,
)
_AI_TRAILING_FILLER_RE = re.compile(
    r"[，,。！!\s]*(?:请问还有什么(?:其他)?我可以帮(?:助)?您(?:的吗)?[？?]?|"
    r"如果(?:您)?还有(?:任何)?(?:其他)?问题[，,]?(?:请)?随时(?:告诉我|联系我|提问)[。！!]?|"
    r"如有(?:任何)?(?:其他)?需要[，,]?(?:请)?随时(?:告诉我|联系我)[。！!]?|"
    r"希望(?:以上内容|这些信息|这)?(?:能)?对您有所帮助[。！!]?|"
    r"祝您(?:今天|生活|工作)?愉快[。！!]?)\s*$",
    re.IGNORECASE,
)
_AI_STANDALONE_FILLER_RE = re.compile(
    r"^\s*(?:请问还有什么(?:其他)?我可以帮(?:助)?您(?:的吗)?[？?]?|"
    r"很高兴为您服务[。！!]?|"
    r"如有(?:任何)?问题[，,]?随时告诉我[。！!]?|"
    r"希望对您有所帮助[。！!]?)\s*$"
)


@dataclass(frozen=True, slots=True)
class BubblePolicy:
    """Tunable starting values, not measurements or gateway/client settings."""

    max_chars: int = 40
    max_bubbles: int = 4
    strip_actions: bool = True
    max_tokens: int = 300
    typing_ms_per_char: float = 35

    def __post_init__(self) -> None:
        if self.max_chars < 1 or not 1 <= self.max_bubbles <= 4:
            raise ValueError("max_chars must be positive; max_bubbles must be between 1 and 4")
        if self.max_tokens < 1 or self.typing_ms_per_char < 0:
            raise ValueError("max_tokens must be positive; typing_ms_per_char cannot be negative")


DEFAULT_BUBBLE_POLICY = BubblePolicy()


@dataclass(frozen=True, slots=True)
class Bubble:
    kind: BubbleKind
    # For media this is the server candidate's transcript/description, never model text.
    text: str
    media_id: str | None = None


@dataclass(frozen=True, slots=True)
class ShapedBubble:
    """A cleaned chat bubble ready for delivery, including pacing metadata."""

    kind: BubbleKind
    text: str
    media_id: str | None = None
    typing_delay_ms: int = 0

    def to_bubble(self) -> Bubble:
        return Bubble(kind=self.kind, text=self.text, media_id=self.media_id)


@dataclass(frozen=True, slots=True)
class TraceWarning:
    """Safe metadata for the caller to persist in prompt_trace (no raw content)."""

    code: str
    source_index: int | None = None


@dataclass(frozen=True, slots=True)
class ParseResult:
    bubbles: tuple[Bubble, ...]
    warnings: tuple[TraceWarning, ...]
    used_fallback: bool

    @property
    def needs_retry(self) -> bool:
        return not self.bubbles


@dataclass(frozen=True, slots=True)
class ShapeResult:
    """Structured result of v0.5 de-AI bubble shaping."""

    bubbles: tuple[ShapedBubble, ...]
    warnings: tuple[TraceWarning, ...]
    used_fallback: bool
    skipped: bool = False

    @property
    def needs_retry(self) -> bool:
        return not self.skipped and not self.bubbles


def is_skip_reply(output: str) -> bool:
    """Return True if the model explicitly opted out of speaking in a group turn."""
    stripped = BUBBLE_EDGE_RE.sub("", output).strip()
    return bool(_SKIP_RE.match(stripped))


def compute_typing_delay_ms(
    text: str,
    *,
    policy: BubblePolicy = DEFAULT_BUBBLE_POLICY,
    min_ms: int = 240,
    max_ms: int = 2400,
    base_ms: int = 160,
) -> int:
    """Estimate natural typing duration in milliseconds for one chat bubble."""
    if policy.typing_ms_per_char <= 0:
        return 0
    visible_chars = len(text.strip())
    if visible_chars == 0:
        return 0
    estimate = base_ms + int(round(visible_chars * policy.typing_ms_per_char))
    return max(min_ms, min(max_ms, estimate))


def _without_actions(text: str) -> str:
    # Strip nested, mixed-width parentheses, including truncated action tails.
    depth = 0
    kept = []
    for char in text:
        if char in "（(":
            depth += 1
        elif char in "）)":
            depth = max(0, depth - 1)
        elif depth == 0:
            kept.append(char)
    return "".join(kept)


def _short_parts(text: str, limit: int) -> list[str]:
    text = " ".join(text.split())
    if len(text) <= limit:
        return [text] if text else []
    sentences = re.findall(r"[^。！？!?～~…]+[。！？!?～~…]*|[。！？!?～~…]+", text)
    parts = []
    for sentence in sentences:
        current = ""
        # Preserve SillyTavern macros even at a length boundary.
        for unit in re.findall(r"\{\{[^{}\n]+\}\}|.", sentence):
            if current and len(current) + len(unit) > limit:
                parts.append(current.strip())
                current = ""
            current += unit
        if current.strip():
            parts.append(current.strip())
    return parts


def _fallback_sources(text: str, strip_actions: bool) -> list[str]:
    # Keep actions/media together so malformed interiors cannot become dialogue.
    sources = []
    current = []
    depth = 0
    in_media = False
    for index, char in enumerate(text):
        if _MEDIA_START.match(text, index):
            in_media = True
        elif char == "]":
            in_media = False
        if strip_actions and char in "（(":
            depth += 1
        elif strip_actions and char in "）)":
            depth = max(0, depth - 1)
        if char in "\r\n" and depth == 0 and not in_media:
            sources.append("".join(current))
            current = []
        else:
            current.append(char)
    sources.append("".join(current))
    return sources


def parse_bubbles(
    output: str,
    *,
    voice_candidates: Mapping[str, str] | None = None,
    sticker_candidates: Mapping[str, str] | None = None,
    policy: BubblePolicy = DEFAULT_BUBBLE_POLICY,
) -> ParseResult:
    """Parse one completed model reply, returning warnings and an empty/retry signal.

    Candidate maps contain this turn's IDs and trusted transcript/description.
    Invalid or mixed media bubbles are dropped before cleanup or length splitting.
    Partial tags are recovered only when there are no complete tagged bubbles.
    """
    matches = list(BUBBLE_TAG_RE.finditer(output))
    warnings: list[TraceWarning] = []
    if matches:
        sources = [match.group(1) for match in matches]
        outside = BUBBLE_TAG_RE.sub("", output).strip()
        if outside:
            warnings.append(TraceWarning("outside_tags_ignored"))
    else:
        warnings.append(TraceWarning("fallback_split"))
        sources = _fallback_sources(BUBBLE_EDGE_RE.sub("\n", output), policy.strip_actions)

    bubbles = []
    for index, source in enumerate(sources):
        source = source.strip()
        if not source:
            continue
        media = list(_MEDIA.finditer(source))
        if _MEDIA_START.search(source):
            valid = True
            for item in media:
                candidates = voice_candidates if item[1] == "语音" else sticker_candidates
                if not candidates or not candidates.get(item[2].strip(), "").strip():
                    warnings.append(TraceWarning("invalid_media_id", index))
                    valid = False
            if len(media) != 1 or media[0].group(0) != source:
                warnings.append(TraceWarning("malformed_media_bubble", index))
                valid = False
            if valid:
                item = media[0]
                candidates = voice_candidates if item[1] == "语音" else sticker_candidates
                media_id = item[2].strip()
                kind: BubbleKind = "voice" if item[1] == "语音" else "sticker"
                bubbles.append(Bubble(kind, candidates[media_id].strip(), media_id))
            continue
        if policy.strip_actions:
            source = _without_actions(source)
        # Remaining broken tag edges are format, not dialogue.
        source = BUBBLE_EDGE_RE.sub("", source)
        bubbles.extend(Bubble("text", text) for text in _short_parts(source, policy.max_chars))

    if len(bubbles) > policy.max_bubbles:
        warnings.append(TraceWarning("bubble_limit"))
    kept = tuple(bubbles[: policy.max_bubbles])
    if not kept:
        warnings.append(TraceWarning("empty_reply"))
    return ParseResult(kept, tuple(warnings), used_fallback=not matches)


def _protect_code_and_urls(text: str) -> tuple[str, dict[str, str]]:
    """Replace fenced code blocks and URLs with sentinel tokens before shaping."""
    placeholders: dict[str, str] = {}
    code_counter = 0
    url_counter = 0

    def _replace_code(match: re.Match[str]) -> str:
        nonlocal code_counter
        block = match.group(0)
        # If the model wrapped <bubble> tags in a markdown fence, unwrap instead of protecting.
        if BUBBLE_TAG_RE.search(block):
            inner = re.sub(r"^```[A-Za-z0-9_+-]*\r?\n", "", block)
            return inner.removesuffix("```")
        token = f"\x00CODE{code_counter}\x00"
        code_counter += 1
        placeholders[token] = block
        return token

    protected = _FENCED_CODE_RE.sub(_replace_code, text)

    def _replace_md_link(match: re.Match[str]) -> str:
        nonlocal url_counter
        label = match.group(1).strip()
        url = match.group(2).strip()
        token = f"\x00URL{url_counter}\x00"
        url_counter += 1
        placeholders[token] = url
        if not label or label == url:
            return token
        return f"{label} {token}"

    protected = _MARKDOWN_LINK_RE.sub(_replace_md_link, protected)

    def _replace_url(match: re.Match[str]) -> str:
        nonlocal url_counter
        raw_url = match.group(0)
        trailing = ""
        while raw_url and raw_url[-1] in ".,!?;:。，！？；：":
            trailing = raw_url[-1] + trailing
            raw_url = raw_url[:-1]
        token = f"\x00URL{url_counter}\x00"
        url_counter += 1
        placeholders[token] = raw_url
        return f"{token}{trailing}"

    protected = _RAW_URL_RE.sub(_replace_url, protected)
    return protected, placeholders


def _restore_placeholders(text: str, placeholders: Mapping[str, str]) -> str:
    if not placeholders:
        return text
    return _PLACEHOLDER_TOKEN_RE.sub(lambda m: placeholders.get(m.group(0), m.group(0)), text)


def _without_actions_preserving_placeholders(text: str) -> str:
    """Strip parenthetical stage actions while preserving spans containing URL/code placeholders."""
    kept: list[str] = []
    span: list[str] = []
    depth = 0
    for char in text:
        if char in "（(":
            depth += 1
            span.append(char)
        elif char in "）)":
            if depth > 0:
                span.append(char)
                depth -= 1
                if depth == 0:
                    segment = "".join(span)
                    if "\x00URL" in segment or "\x00CODE" in segment:
                        kept.append(segment)
                    span.clear()
            # Drop stray unmatched closing parentheses.
        elif depth > 0:
            span.append(char)
        else:
            kept.append(char)
    if span:
        tail = "".join(span)
        if "\x00URL" in tail or "\x00CODE" in tail:
            kept.append(tail)
    return "".join(kept)


def _strip_de_ai_noise(text: str, *, strip_actions: bool) -> str:
    cleaned = _TEMPLATE_USER_MACRO_RE.sub("指挥官", text)
    cleaned = _TEMPLATE_OTHER_MACRO_RE.sub("", cleaned)
    cleaned = _STAGE_LINE_RE.sub("", cleaned)
    # Unwrap Markdown formatting before asterisk action removal so **bold** keeps its text.
    cleaned = _MD_HEADING_RE.sub("", cleaned)
    cleaned = _MD_BLOCKQUOTE_RE.sub("", cleaned)
    cleaned = _MD_BULLET_RE.sub("", cleaned)
    cleaned = _MD_BOLD_STAR_RE.sub(r"\1", cleaned)
    cleaned = _MD_BOLD_UNDER_RE.sub(r"\1", cleaned)
    cleaned = _MD_STRIKE_RE.sub(r"\1", cleaned)
    cleaned = _MD_INLINE_CODE_RE.sub(r"\1", cleaned)
    if strip_actions:
        cleaned = _ASTERISK_ACTION_RE.sub("", cleaned)
        cleaned = _MULTILINE_ASTERISK_ACTION_RE.sub("", cleaned)
        cleaned = _without_actions_preserving_placeholders(cleaned)
    cleaned = BUBBLE_EDGE_RE.sub("", cleaned)
    cleaned = _AI_LEADING_FILLER_RE.sub("", cleaned)
    cleaned = _AI_TRAILING_FILLER_RE.sub("", cleaned)
    if _AI_STANDALONE_FILLER_RE.match(cleaned):
        return ""
    return cleaned.strip()


def _split_preserving_tokens(
    text: str, *, limit: int, placeholders: Mapping[str, str]
) -> list[str]:
    """Split text into short bubbles without ever breaking code blocks or URLs."""
    # If the segment contains a fenced code block, preserve its line breaks intact.
    if "\x00CODE" in text:
        parts: list[str] = []
        cursor = 0
        for match in re.finditer(r"\x00CODE\d+\x00", text):
            before = text[cursor : match.start()].strip()
            if before:
                parts.extend(
                    _split_preserving_tokens(before, limit=limit, placeholders=placeholders)
                )
            parts.append(_restore_placeholders(match.group(0), placeholders).strip())
            cursor = match.end()
        after = text[cursor:].strip()
        if after:
            parts.extend(_split_preserving_tokens(after, limit=limit, placeholders=placeholders))
        return [part for part in parts if part]

    normalized = " ".join(text.split())
    if not normalized:
        return []
    restored_whole = _restore_placeholders(normalized, placeholders)
    if len(restored_whole) <= limit:
        return [restored_whole]

    # Split on sentence boundaries while keeping URL placeholders atomic.
    sentences = re.findall(r"[^。！？!?～~…]+[。！？!?～~…]*|[。！？!?～~…]+", normalized)
    parts = []
    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue
        restored_sentence = _restore_placeholders(sentence, placeholders)
        if len(restored_sentence) <= limit:
            parts.append(restored_sentence)
            continue
        # If a URL lives in this sentence, keep the URL intact as an unbreakable unit.
        tokens = re.findall(r"\x00URL\d+\x00|.", sentence)
        current = ""
        for token in tokens:
            piece = placeholders.get(token, token)
            if current and len(current) + len(piece) > limit:
                if current.strip():
                    parts.append(current.strip())
                current = piece
            else:
                current += piece
        if current.strip():
            parts.append(current.strip())
    return parts


def shape_reply(
    output: str,
    *,
    voice_candidates: Mapping[str, str] | None = None,
    sticker_candidates: Mapping[str, str] | None = None,
    policy: BubblePolicy = DEFAULT_BUBBLE_POLICY,
    allow_skip: bool = False,
) -> ShapeResult:
    """Shape a raw model reply into 1..N natural short bubbles with typing delays.

    Supports both ``<bubble>...</bubble>`` tags and ``//`` delimiters, removes
    Markdown structure, customer-service filler, and stage-play actions, while
    protecting fenced code blocks and URLs from corruption.
    """
    if allow_skip and is_skip_reply(output):
        return ShapeResult(bubbles=(), warnings=(), used_fallback=False, skipped=True)

    protected, placeholders = _protect_code_and_urls(output)
    warnings: list[TraceWarning] = []
    used_fallback = False

    matches = list(BUBBLE_TAG_RE.finditer(protected))
    if matches:
        raw_sources: list[str] = []
        for match in matches:
            segment = match.group(1)
            raw_sources.extend(_SLASH_SPLIT_RE.split(segment))
        outside = BUBBLE_TAG_RE.sub("", protected).strip()
        if outside:
            warnings.append(TraceWarning("outside_tags_ignored"))
    elif "//" in protected:
        raw_sources = _SLASH_SPLIT_RE.split(BUBBLE_EDGE_RE.sub("\n", protected))
    else:
        used_fallback = True
        warnings.append(TraceWarning("fallback_split"))
        raw_sources = _fallback_sources(BUBBLE_EDGE_RE.sub("\n", protected), policy.strip_actions)

    shaped: list[ShapedBubble] = []
    for index, raw_segment in enumerate(raw_sources):
        segment = raw_segment.strip()
        if not segment:
            continue
        # Validate media tokens before any cleanup or splitting.
        if _MEDIA_START.search(segment):
            media = list(_MEDIA.finditer(segment))
            valid = True
            for item in media:
                candidates = voice_candidates if item[1] == "语音" else sticker_candidates
                if not candidates or not candidates.get(item[2].strip(), "").strip():
                    warnings.append(TraceWarning("invalid_media_id", index))
                    valid = False
            if len(media) != 1 or media[0].group(0) != segment:
                warnings.append(TraceWarning("malformed_media_bubble", index))
                valid = False
            if valid:
                item = media[0]
                candidates = voice_candidates if item[1] == "语音" else sticker_candidates
                media_id = item[2].strip()
                kind: BubbleKind = "voice" if item[1] == "语音" else "sticker"
                caption = candidates[media_id].strip()
                shaped.append(
                    ShapedBubble(
                        kind=kind,
                        text=caption,
                        media_id=media_id,
                        typing_delay_ms=compute_typing_delay_ms(caption, policy=policy),
                    )
                )
            continue

        cleaned = _strip_de_ai_noise(segment, strip_actions=policy.strip_actions)
        if not cleaned:
            continue

        # Split multi-line untagged text cleanly while keeping fenced code blocks whole.
        lines = [cleaned] if "\x00CODE" in cleaned else [ln.strip() for ln in cleaned.splitlines()]
        for line in lines:
            if not line:
                continue
            for piece in _split_preserving_tokens(
                line, limit=policy.max_chars, placeholders=placeholders
            ):
                if piece:
                    shaped.append(
                        ShapedBubble(
                            kind="text",
                            text=piece,
                            media_id=None,
                            typing_delay_ms=compute_typing_delay_ms(piece, policy=policy),
                        )
                    )

    if len(shaped) > policy.max_bubbles:
        warnings.append(TraceWarning("bubble_limit"))
    kept = tuple(shaped[: policy.max_bubbles])
    if not kept:
        warnings.append(TraceWarning("empty_reply"))
    return ShapeResult(bubbles=kept, warnings=tuple(warnings), used_fallback=used_fallback)


def render_bubbles(text: str, *, policy: BubblePolicy = DEFAULT_BUBBLE_POLICY) -> str:
    """Normalize a template reply with the same parser; no media allowed by default."""
    return "\n".join(
        f"<bubble>{bubble.text}</bubble>" for bubble in parse_bubbles(text, policy=policy).bubbles
    )


def history_backfill(bubbles: Sequence[Bubble]) -> str:
    """Render a recent-window assistant turn with media text instead of media IDs.

    Pass parsed/validated bubbles. This function does not mutate a window, fetch
    media, replay assets, or reparse its output as a model reply.
    """
    labels = {"voice": "语音", "sticker": "表情"}
    parts = []
    for bubble in bubbles:
        text = bubble.text
        if bubble.kind != "text":
            text = f"[{labels[bubble.kind]}: {text}]"
        parts.append(f"<bubble>{text}</bubble>")
    return "\n".join(parts)


def bind_message_fields(
    bubbles: Sequence[Bubble],
    *,
    turn_id: str,
    bubble_index: int,
    types: Mapping[BubbleKind, str],
) -> list[dict[str, str | int | None]]:
    """Illustrative boundary adapter, not a frozen #15 API or database model.

    Callers supply turn identity, first index and external type names explicitly.
    Regeneration/retries must obtain their identity from the owning chat engine.
    """
    return [
        {
            "turn_id": turn_id,
            "bubble_index": bubble_index + offset,
            "type": types[bubble.kind],
            "content": bubble.text,
            "media_id": bubble.media_id,
        }
        for offset, bubble in enumerate(bubbles)
    ]
