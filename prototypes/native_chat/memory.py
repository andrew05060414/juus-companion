"""Long-term recall for the native chat prototype (ADR-0004 §3, Issue #21).

The model only sees the last few messages of a lane. ``MemoryAdapter`` lets the
engine pull a few older, relevant user messages back into the prompt, each with
its source message ID so a recall can always be traced to what was said.

Only the local keyword implementation exists here. A Chronicle / Mnemosyne
adapter would implement the same protocol; it is deliberately not wired in, and
nothing in this module writes to any external memory store.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

_WORD = re.compile(r"[A-Za-z0-9]{2,}")
_HAN_RUN = re.compile(r"[一-鿿]+")
# Bigrams that carry no topic on their own; matching only these is not evidence.
_STOP_BIGRAMS = frozenset(
    """
    我们 你们 他们 她们 什么 怎么 这个 那个 一个 一下 一点 是不 不是 我的 你的 她的
    今天 现在 还是 就是 可以 没有 有点 有没 没有 知道 觉得 记得 还记 记不 是哪 哪天
    一直 已经 然后 因为 所以 但是 如果 这么 那么 这样 那样 真的 好像 应该 我是 你是
    在吗 好的 嗯嗯 哈哈 谢谢 晚安 早安 指挥 挥官 我在 你在 有一 一场 一次 这件 件事
    """.split()
)


@dataclass(frozen=True, slots=True)
class MemoryHit:
    """One recalled message, anchored to where it came from."""

    source_id: str
    at: str
    text: str
    matched: tuple[str, ...]


class MemoryAdapter(Protocol):
    """Recall interface shared by the local store and any future Chronicle adapter.

    ``older`` holds the lane's messages that fell out of the prompt window; an
    adapter backed by an external store may ignore it and search by
    ``character_id`` instead. Implementations must stay inside one character's
    private chat and return nothing rather than a weak guess.
    """

    def recall(
        self,
        *,
        character_id: str,
        query: str,
        older: Sequence[Mapping[str, str]],
        limit: int = 3,
    ) -> tuple[MemoryHit, ...]: ...


def _terms(text: str) -> set[str]:
    terms = {word.lower() for word in _WORD.findall(text)}
    for run in _HAN_RUN.findall(text):
        terms.update(run[i : i + 2] for i in range(len(run) - 1))
    return terms - _STOP_BIGRAMS


class LocalKeywordMemory:
    """Deterministic keyword recall over older messages of the same lane.

    Only the user's own messages are recalled: they are what the user actually
    said, while old assistant replies could repeat an earlier mistake.
    """

    def __init__(self, *, max_chars: int = 120) -> None:
        self.max_chars = max_chars

    def recall(
        self,
        *,
        character_id: str,
        query: str,
        older: Sequence[Mapping[str, str]],
        limit: int = 3,
    ) -> tuple[MemoryHit, ...]:
        del character_id  # ``older`` is already limited to this character's lane.
        wanted = _terms(query)
        if not wanted or limit <= 0:
            return ()
        scored: list[tuple[int, int, MemoryHit]] = []
        for position, row in enumerate(older):
            if row.get("role") != "user":
                continue
            content = row.get("content", "")
            matched = wanted & _terms(content)
            if not matched:
                continue
            hit = MemoryHit(
                source_id=row.get("id", ""),
                at=row.get("at", ""),
                text=content[: self.max_chars],
                matched=tuple(sorted(matched)),
            )
            scored.append((len(matched), position, hit))
        scored.sort(key=lambda item: (-item[0], -item[1]))
        best = sorted(scored[:limit], key=lambda item: item[1])
        return tuple(hit for _, _, hit in best)


def _local_date(at: str) -> str:
    try:
        return datetime.fromisoformat(at).astimezone().date().isoformat()
    except ValueError:
        return at[:10]


def memory_block(hits: Sequence[MemoryHit]) -> str:
    lines = "\n".join(f"- （{_local_date(hit.at)}）指挥官说过：「{hit.text}」" for hit in hits)
    return (
        "下面是和指挥官更早的聊天里、和当前话题相关的原话，只在自然时引用；"
        "不确定就别提，不要编造没说过的细节，也不要说你在“查记录”：\n" + lines
    )
