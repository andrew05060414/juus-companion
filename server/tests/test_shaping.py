"""Unit tests for v0.5 de-AI bubble shaping and typing delay estimation."""

from __future__ import annotations

from juus_server.bubbles import (
    BubblePolicy,
    compute_typing_delay_ms,
    is_skip_reply,
    shape_reply,
)


def test_shape_reply_supports_bubble_tags_and_slash_delimiters() -> None:
    tagged = shape_reply("<bubble>先歇会儿。</bubble><bubble>茶给你倒好了。</bubble>")
    assert [b.text for b in tagged.bubbles] == ["先歇会儿。", "茶给你倒好了。"]
    assert not tagged.used_fallback

    slashed = shape_reply("刚忙完？ // 先喝口水 // 剩下的等会儿再看")
    assert [b.text for b in slashed.bubbles] == ["刚忙完？", "先喝口水", "剩下的等会儿再看"]
    assert not slashed.used_fallback

    mixed = shape_reply("<bubble>第一句 // 第二句</bubble><bubble>第三句</bubble>")
    assert [b.text for b in mixed.bubbles] == ["第一句", "第二句", "第三句"]


def test_shape_reply_strips_markdown_customer_service_and_stage_actions() -> None:
    raw = (
        "### 今日安排\n"
        "- **先去吃饭** *走近你递上毛巾*（微笑）\n"
        "- 很高兴为您服务，吃完记得早点休息。\n"
        "旁白：她安静地看着你\n"
        "请问还有什么我可以帮您的吗？"
    )
    result = shape_reply(raw)
    texts = [b.text for b in result.bubbles]
    assert texts == ["今日安排", "先去吃饭", "吃完记得早点休息。"]
    joined = " ".join(texts)
    assert "**" not in joined
    assert "###" not in joined
    assert "*" not in joined
    assert "（" not in joined
    assert "旁白" not in joined
    assert "很高兴为您服务" not in joined
    assert "还有什么我可以帮您" not in joined


def test_shape_reply_preserves_urls_and_fenced_code_blocks() -> None:
    url = "https://example.invalid/docs/juus/guide?tab=chat&mode=sse"
    raw = f"看这个链接 {url} // 顺便把命令发你\n```python\n# keep // comment\nprint(1 + 2)\n```"
    result = shape_reply(raw, policy=BubblePolicy(max_chars=24))
    texts = [b.text for b in result.bubbles]
    assert any(url in item for item in texts)
    assert any("```python\n# keep // comment\nprint(1 + 2)\n```" == item for item in texts)


def test_shape_reply_preserves_urls_inside_fullwidth_and_ascii_parentheses() -> None:
    fullwidth = shape_reply("看这个（https://example.com/a）挺好")
    assert [b.text for b in fullwidth.bubbles] == ["看这个（https://example.com/a）挺好"]

    ascii_paren = shape_reply("看这个(https://example.com/a)挺好")
    assert [b.text for b in ascii_paren.bubbles] == ["看这个(https://example.com/a)挺好"]

    mixed = shape_reply("（微笑）看这个（https://example.com/a）挺好（点头）")
    assert [b.text for b in mixed.bubbles] == ["看这个（https://example.com/a）挺好"]


def test_shape_reply_preserves_arithmetic_asterisks_and_caps_bubble_count() -> None:
    arith = shape_reply("<bubble>3*5=15</bubble><bubble>2*4=8</bubble>")
    assert [b.text for b in arith.bubbles] == ["3*5=15", "2*4=8"]

    many = shape_reply(" // ".join(f"第{i}条短消息" for i in range(7)))
    assert len(many.bubbles) == 4
    assert any(w.code == "bubble_limit" for w in many.warnings)


def test_shape_reply_handles_skip_and_typing_delays() -> None:
    assert is_skip_reply("SKIP")
    assert is_skip_reply("[skip]")
    skipped = shape_reply("[SKIP]", allow_skip=True)
    assert skipped.skipped
    assert not skipped.needs_retry
    assert skipped.bubbles == ()

    default_policy = BubblePolicy(typing_ms_per_char=35)
    short_delay = compute_typing_delay_ms("嗯。", policy=default_policy)
    long_delay = compute_typing_delay_ms(
        "这是一条稍微长一点的晚安提醒消息。", policy=default_policy
    )
    assert 240 <= short_delay < long_delay <= 2400
    assert compute_typing_delay_ms("立即返回", policy=BubblePolicy(typing_ms_per_char=0)) == 0
