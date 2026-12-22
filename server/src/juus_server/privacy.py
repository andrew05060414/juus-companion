"""Fail-closed group chat privacy gate for Chronicle and cross-conversation memories.

Design inspired by OpenFish's ``rooms/privacy.ts`` allowlist boundary:
- Group chats are strictly fail-closed: only explicitly allowlisted safe categories
  (``name``, ``taste``, ``hobby``, and same-group ``group_shared``) may enter a group prompt.
- Private direct-chat or Chronicle items touching health, finance, work stress,
  private vents, addresses/PII, or secrets/credentials are blocked from group chats even
  when mislabelled with an allowlisted category.
- Hard credentials/secrets are stripped in direct chats as well so raw tokens never enter
  model prompts.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

GROUP_SAFE_CATEGORIES: frozenset[str] = frozenset({"name", "taste", "hobby", "group_shared"})
DIRECT_BLOCKED_CATEGORIES: frozenset[str] = frozenset({"secret", "credential"})
SENSITIVE_CATEGORIES: frozenset[str] = frozenset(
    {
        "health",
        "medical",
        "finance",
        "money",
        "work",
        "work_stress",
        "private_vent",
        "vent",
        "private",
        "address",
        "location",
        "pii",
        "secret",
        "credential",
        "relationship_private",
    }
)

_CATEGORY_LABELS: dict[str, str] = {
    "name": "称呼",
    "taste": "口味偏好",
    "hobby": "共同爱好",
    "group_shared": "本群聊过",
}

_SENSITIVE_DOMAIN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "secret",
        re.compile(
            r"(?i)(?:"
            r"\bsk-[A-Za-z0-9_-]{8,}\b|"
            r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b|"
            r"\bAKIA[0-9A-Z]{8,}\b|"
            r"\bBearer\s+[A-Za-z0-9._\-+=]{8,}|"
            r"-----BEGIN\s+(?:RSA|DSA|EC|OPENSSH|PGP)?\s*PRIVATE\s+KEY-----|"
            r"\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret[_-]?key|password|passwd|private[_-]?key|cookie|otp)\b|"
            r"密钥|密码|令牌|口令|验证码|私钥|通行证"
            r")"
        ),
    ),
    (
        "health",
        re.compile(
            r"(?i)(?:"
            r"生病|看病|医院|体检|吃药|药方|抑郁|焦虑|失眠|手术|诊断|医生|发烧|头痛|胃痛|头疼|胃疼|血压|血糖|挂号|病历|症状|感冒药|止痛药|心理咨询|"
            r"\b(?:hospital|diagnosis|medication|prescription|therapy|depression|anxiety|insomnia|medical|symptom|doctor|clinic|blood\s+pressure|illness)\b"
            r")"
        ),
    ),
    (
        "finance",
        re.compile(
            r"(?i)(?:"
            r"工资|薪资|年薪|月薪|存款|银行卡|信用卡|贷款|房贷|车贷|负债|欠款|股票|基金|亏了|账单|报税|税单|余额|转账|理财|发薪|奖金多少|资产|"
            r"\b(?:salary|income|bank\s+account|credit\s+card|mortgage|debt|loan|tax\s+return|portfolio|net\s+worth|paycheck|payroll|tuition\s+bill)\b"
            r")"
        ),
    ),
    (
        "work_stress",
        re.compile(
            r"(?i)(?:"
            r"老板|上司|领导骂|加班|裁员|离职|绩效|职场|同事烦|工作压力|工作烦恼|不想上班|被骂|甩锅|内耗|面试挂|升职失败|述职|"
            r"\b(?:boss|manager|layoff|fired|pip|performance\s+review|coworker|work\s+stress|burnout|overtime|resign|quit\s+my\s+job)\b"
            r")"
        ),
    ),
    (
        "private_vent",
        re.compile(
            r"(?i)(?:"
            r"别告诉别人|只跟你说|私下说|秘密|别外传|吵架|分手|崩溃|压力好大|好难受|委屈|偷偷吐槽|私密|别在群里说|"
            r"\b(?:don't\s+tell\s+anyone|between\s+us|keep\s+this\s+secret|private\s+vent|venting|mental\s+breakdown|crying\s+alone)\b"
            r")"
        ),
    ),
    (
        "address_pii",
        re.compile(
            r"(?i)(?:"
            r"住址|家庭地址|家住在|小区|门牌|单元|楼栋|身份证|护照号|手机号|电话号码|个人邮箱|邮编|"
            r"\b(?:home\s+address|street\s+address|zip\s*code|passport|ssn|social\s+security|phone\s+number)\b|"
            r"\b\d{1,5}\s+[A-Za-z][A-Za-z0-9\s]{1,24}\s+(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Dr|Drive|Ln|Lane|Way)\b|"
            r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b|"
            r"(?<!\d)1[3-9]\d{9}(?!\d)|"
            r"\b\d{3}-\d{3}-\d{4}\b|"
            r"\b(?:\d{1,3}\.){3}\d{1,3}\b"
            r")"
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class MemoryItem:
    """One read-only memory snippet returned by Chronicle or local store."""

    id: str
    content: str
    category: str = "unknown"
    source: str = "chronicle"
    conversation_id: str | None = None
    created_at: str | None = None
    tags: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "content": self.content,
            "category": self.category,
            "source": self.source,
            "conversation_id": self.conversation_id,
            "created_at": self.created_at,
            "tags": list(self.tags),
        }


@dataclass(frozen=True, slots=True)
class BlockedMemory:
    """Sanitized audit record for a filtered-out memory (never logs raw private text)."""

    item_id: str
    category: str
    source: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "category": self.category,
            "source": self.source,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class PrivacyFilterResult:
    """Output of the fail-closed privacy gate."""

    conversation_kind: str
    conversation_id: str
    allowed: tuple[MemoryItem, ...]
    blocked: tuple[BlockedMemory, ...]


def normalize_category(raw: str | None) -> str:
    clean = (raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    return clean or "unknown"


def detect_sensitive_domains(text: str, tags: Sequence[str] = ()) -> tuple[str, ...]:
    """Return all sensitive privacy domains detected in ``text`` or ``tags``."""
    combined = "\n".join([text or "", *(str(tag) for tag in tags if tag)])
    matched: list[str] = []
    for domain, pattern in _SENSITIVE_DOMAIN_PATTERNS:
        if pattern.search(combined):
            matched.append(domain)
    for raw_tag in tags:
        norm_tag = normalize_category(str(raw_tag))
        if norm_tag in SENSITIVE_CATEGORIES and norm_tag not in matched:
            matched.append(norm_tag)
    return tuple(matched)


def filter_memories_for_context(
    items: Sequence[MemoryItem],
    *,
    conversation_kind: str,
    conversation_id: str,
) -> PrivacyFilterResult:
    """Filter read-only memories using a strict fail-closed policy for group chats."""
    kind = (conversation_kind or "").strip().lower()
    allowed: list[MemoryItem] = []
    blocked: list[BlockedMemory] = []

    for item in items:
        content = item.content.strip()
        category = normalize_category(item.category)
        source = (item.source or "unknown").strip().lower()

        if not content:
            blocked.append(BlockedMemory(item.id, category, source, "empty_content"))
            continue

        detected_domains = detect_sensitive_domains(content, item.tags)

        if kind == "group":
            # Fail-closed Rule 1: Only explicit allowlisted categories may pass.
            if category not in GROUP_SAFE_CATEGORIES:
                blocked.append(
                    BlockedMemory(item.id, category, source, f"category_not_allowlisted:{category}")
                )
                continue

            # Fail-closed Rule 2: Group-scoped memories may only be recalled in the same group.
            if category == "group_shared" or source == "group_chat":
                if not item.conversation_id or item.conversation_id != conversation_id:
                    blocked.append(
                        BlockedMemory(item.id, category, source, "cross_group_boundary")
                    )
                    continue

            # Fail-closed Rule 3: Defense-in-depth sensitive content scan even on safe categories.
            if detected_domains:
                blocked.append(
                    BlockedMemory(
                        item.id,
                        category,
                        source,
                        f"sensitive_content:{','.join(detected_domains)}",
                    )
                )
                continue

            allowed.append(item)
            continue

        if kind == "direct":
            # Direct chats may use Chronicle/personal context, but still strip raw secrets.
            if category in DIRECT_BLOCKED_CATEGORIES or "secret" in detected_domains:
                blocked.append(BlockedMemory(item.id, category, source, "secret_stripped"))
                continue
            # Do not pull another unrelated conversation's scoped memory into a different DM.
            if (
                source in {"direct_chat", "group_chat"}
                and item.conversation_id
                and item.conversation_id != conversation_id
            ):
                blocked.append(
                    BlockedMemory(item.id, category, source, "other_conversation_scoped")
                )
                continue
            allowed.append(item)
            continue

        # Unknown conversation kind -> fail closed.
        blocked.append(BlockedMemory(item.id, category, source, f"unknown_kind:{kind}"))

    return PrivacyFilterResult(
        conversation_kind=kind,
        conversation_id=conversation_id,
        allowed=tuple(allowed),
        blocked=tuple(blocked),
    )


def format_memory_prompt_note(
    allowed_items: Sequence[MemoryItem],
    *,
    is_group: bool,
) -> str | None:
    """Render filtered read-only memories into a concise system prompt note."""
    if not allowed_items:
        return None
    lines: list[str] = []
    for item in allowed_items:
        category = normalize_category(item.category)
        label = _CATEGORY_LABELS.get(category, "背景")
        lines.append(f"- [{label}] {item.content.strip()}")

    if is_group:
        return (
            "【群聊公开记忆（已通过隐私白名单，仅限称呼/口味/共同爱好/本群说过的话）】\n"
            + "\n".join(lines)
            + "\n严禁提及任何未列出的私聊话题、健康、财务、工作烦恼、住址或私密吐槽。"
        )
    return (
        "【指挥官近期背景（只读记忆，自然参考即可，不要生硬背诵）】\n"
        + "\n".join(lines)
    )
