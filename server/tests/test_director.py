"""Unit tests and multi-round 3~5 character simulations for the zero-LLM group director."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from juus_server.bubbles import ShapedBubble
from juus_server.chat_engine import ChatEngine
from juus_server.director import (
    DEFAULT_RELATIONSHIPS,
    DirectorConfig,
    GroupPromptPrefixCache,
    RuleBasedGroupDirector,
    compute_text_similarity,
    filter_group_bubbles,
    is_group_filler,
)
from juus_server.personas import INITIAL_PERSONAS, PERSONA_BY_ID
from juus_server.schedule import ScheduleEngine
from juus_server.store import JuusStore

DAYTIME_UTC = datetime(2026, 12, 18, 19, 30, tzinfo=timezone.utc)
DEEP_NIGHT_UTC = datetime(2026, 12, 18, 3, 30, tzinfo=timezone.utc)
REL_MAP = {rel.pair_key: rel for rel in DEFAULT_RELATIONSHIPS}


def test_director_rule_scoring_mentions_reply_topics_cooldown_sleep_and_seed() -> None:
    schedule = ScheduleEngine(seed_salt="juus-v0.5", tz_name="UTC")
    director = RuleBasedGroupDirector(schedule_engine=schedule)
    members = list(INITIAL_PERSONAS)

    # 1. Explicit @mention always wins and preserves mention order.
    state_at = director.start_turn(
        conversation_id="grp:1",
        member_personas=members,
        pending_messages=[{"id": "u1", "content": "@胡滕 今晚放什么唱片"}],
        explicit_mentions=[],
    )
    decision_at = director.next_speaker(
        state=state_at,
        member_personas=members,
        recent_messages=[],
        pending_messages=[{"id": "u1", "content": "@胡滕 今晚放什么唱片"}],
        relationships=REL_MAP,
        now=DEEP_NIGHT_UTC,
    )
    assert decision_at.speaker is not None
    assert decision_at.speaker.id == "ulrich"
    assert decision_at.was_addressed is True
    assert decision_at.status_snapshot is not None
    assert decision_at.status_snapshot.transition_tag == "woken_by_message"

    # 2. Direct quote-reply boosts the replied character above others.
    recent_with_kearsarge = [
        {
            "id": "m10",
            "seq": 10,
            "sender_type": "character",
            "sender_id": "kearsarge",
            "content": "数据整理完了",
        }
    ]
    pending_reply = [{"id": "u2", "content": "这个结论靠谱吗", "reply_to_message_id": "m10"}]
    state_reply = director.start_turn(
        conversation_id="grp:1",
        member_personas=members,
        pending_messages=pending_reply,
        explicit_mentions=[],
    )
    decision_reply = director.next_speaker(
        state=state_reply,
        member_personas=members,
        recent_messages=recent_with_kearsarge,
        pending_messages=pending_reply,
        relationships=REL_MAP,
        now=DAYTIME_UTC,
    )
    assert decision_reply.speaker is not None
    assert decision_reply.speaker.id == "kearsarge"

    # 3. Topic keywords route naturally (music/vinyl/insomnia -> ulrich; data/code/algorithm -> kearsarge).
    pending_tech = [{"id": "u3", "content": "帮我看看这段代码和算法的逻辑bug"}]
    state_tech = director.start_turn(
        conversation_id="grp:1",
        member_personas=members,
        pending_messages=pending_tech,
        explicit_mentions=[],
    )
    decision_tech = director.next_speaker(
        state=state_tech,
        member_personas=members,
        recent_messages=[],
        pending_messages=pending_tech,
        relationships=REL_MAP,
        now=DAYTIME_UTC,
    )
    assert decision_tech.speaker is not None
    assert decision_tech.speaker.id == "kearsarge"

    # 4. Deterministic seed produces identical score ranking across runs.
    state_tech_2 = director.start_turn(
        conversation_id="grp:1",
        member_personas=members,
        pending_messages=pending_tech,
        explicit_mentions=[],
    )
    decision_tech_2 = director.next_speaker(
        state=state_tech_2,
        member_personas=members,
        recent_messages=[],
        pending_messages=pending_tech,
        relationships=REL_MAP,
        now=DAYTIME_UTC,
    )
    assert decision_tech_2.scores == decision_tech.scores

    # 5. Sleeping members stay quiet at 03:30 UTC when nobody is addressed.
    pending_silent = [{"id": "u4", "content": "随便发一句感叹"}]
    state_night = director.start_turn(
        conversation_id="grp:1",
        member_personas=members,
        pending_messages=pending_silent,
        explicit_mentions=[],
    )
    decision_night = director.next_speaker(
        state=state_night,
        member_personas=members,
        recent_messages=[],
        pending_messages=pending_silent,
        relationships=REL_MAP,
        now=DEEP_NIGHT_UTC,
    )
    assert decision_night.speaker is None
    assert decision_night.stop_reason == "below_threshold"

    # 6. Recent-speaker cooldown rotates away from whoever just spoke.
    pending_plain = [{"id": "u5", "content": "大家晚上好呀"}]
    recent_moskva_spoke = [
        {
            "id": "m20",
            "seq": 20,
            "sender_type": "character",
            "sender_id": "moskva",
            "content": "刚值完班",
        }
    ]
    state_cool = director.start_turn(
        conversation_id="grp:1",
        member_personas=[PERSONA_BY_ID["moskva"], PERSONA_BY_ID["belfast"]],
        pending_messages=pending_plain,
        explicit_mentions=[],
    )
    decision_cool = director.next_speaker(
        state=state_cool,
        member_personas=[PERSONA_BY_ID["moskva"], PERSONA_BY_ID["belfast"]],
        recent_messages=recent_moskva_spoke,
        pending_messages=pending_plain,
        relationships=REL_MAP,
        now=DAYTIME_UTC,
    )
    assert decision_cool.speaker is not None
    assert decision_cool.speaker.id == "belfast"


def test_decay_budget_caps_inter_character_chain_at_three_steps() -> None:
    schedule = ScheduleEngine(seed_salt="juus-v0.5", tz_name="UTC")
    director = RuleBasedGroupDirector(
        config=DirectorConfig(max_steps_per_turn=3, budget_decay=0.55, min_budget=0.25),
        schedule_engine=schedule,
    )
    members = list(INITIAL_PERSONAS)
    pending = [{"id": "u-chain", "content": "今晚好冷，想喝点热茶听唱片"}]
    state = director.start_turn(
        conversation_id="grp:chain",
        member_personas=members,
        pending_messages=pending,
        explicit_mentions=[],
    )

    # Simulate each speaker explicitly naming the next teammate to push follow-up scores high.
    chain_replies = {
        "moskva": "贝法快把红茶端上来，外面风太大了。",
        "belfast": "已经热好了，企业要不要也来一杯顺便歇会儿？",
        "enterprise": "行，奇尔沙治你也别盯着数据了。",
        "kearsarge": "收到，胡滕一起来吧。",
        "ulrich": "吵死了，喝完就睡。",
    }
    spoken: list[str] = []
    for _ in range(6):
        decision = director.next_speaker(
            state=state,
            member_personas=members,
            recent_messages=[],
            pending_messages=pending,
            relationships=REL_MAP,
            now=DAYTIME_UTC,
        )
        if decision.speaker is None:
            break
        spoken.append(decision.speaker.id)
        director.record_step_outcome(
            state,
            speaker_id=decision.speaker.id,
            emitted_texts=[chain_replies[decision.speaker.id]],
        )

    assert len(spoken) == 3
    assert len(set(spoken)) == 3  # no same-turn ping-pong loop
    final_decision = director.next_speaker(
        state=state,
        member_personas=members,
        recent_messages=[],
        pending_messages=pending,
        relationships=REL_MAP,
        now=DAYTIME_UTC,
    )
    assert final_decision.speaker is None
    assert final_decision.stop_reason == "max_steps_reached"

    # Without explicit teammate call-outs, decaying budget stops early (below 3 steps).
    casual_pending = [{"id": "u-casual", "content": "随手打个招呼"}]
    casual_state = director.start_turn(
        conversation_id="grp:casual",
        member_personas=members,
        pending_messages=casual_pending,
        explicit_mentions=[],
    )
    casual_spoken: list[str] = []
    for _ in range(4):
        dec = director.next_speaker(
            state=casual_state,
            member_personas=members,
            recent_messages=[],
            pending_messages=casual_pending,
            relationships=REL_MAP,
            now=DAYTIME_UTC,
        )
        if dec.speaker is None:
            assert dec.stop_reason == "below_threshold"
            break
        casual_spoken.append(dec.speaker.id)
        director.record_step_outcome(
            casual_state, speaker_id=dec.speaker.id, emitted_texts=["嗯，我刚看到。"]
        )
    assert 1 <= len(casual_spoken) < 3


def test_group_anti_filler_and_similarity_threshold_filter() -> None:
    assert is_group_filler("+1")
    assert is_group_filler("＋1！")
    assert is_group_filler("同意楼上")
    assert is_group_filler("我完全赞同楼上说的！")
    assert is_group_filler("简单总结一下大家的讨论：")
    assert not is_group_filler("我这边红茶已经泡好了，趁热喝。")

    # Reordered / near-duplicate advice crosses >= 0.55 similarity.
    sim_dup = compute_text_similarity("今晚早点睡，别熬夜了", "别熬夜了，今晚早点睡吧")
    assert sim_dup >= 0.55

    # Distinct contributions stay well below 0.55.
    sim_distinct = compute_text_similarity("先喝杯热茶暖暖手", "我放张黑胶唱片听听")
    assert sim_distinct < 0.55

    candidate_bubbles = [
        ShapedBubble("text", "同意楼上！"),
        ShapedBubble("text", "+1"),
        ShapedBubble("text", "别熬夜了，今晚早点睡吧"),
        ShapedBubble("text", "我放张慢一点的黑胶唱片助眠。"),
    ]
    result = filter_group_bubbles(
        candidate_bubbles,
        recent_group_texts=["今晚早点睡，别熬夜了"],
        similarity_threshold=0.55,
    )
    assert [b.text for b in result.kept] == ["我放张慢一点的黑胶唱片助眠。"]
    reasons = [d.reason for d in result.dropped]
    assert reasons == ["group_filler", "group_filler", "duplicate_similarity"]


def test_per_character_prompt_prefix_cache_hits_and_invalidates_on_roster_change() -> None:
    cache = GroupPromptPrefixCache()
    director = RuleBasedGroupDirector(prefix_cache=cache)
    members_3 = [PERSONA_BY_ID["belfast"], PERSONA_BY_ID["ulrich"], PERSONA_BY_ID["moskva"]]

    msgs_1 = director.build_group_messages(
        conversation_id="grp:tea",
        group_title="港区夜茶",
        speaker=PERSONA_BY_ID["belfast"],
        member_personas=members_3,
        history=[],
        pending_user_texts=["第一轮话题"],
        relationships=REL_MAP,
        status_snapshot=director.schedule.snapshot("belfast", DAYTIME_UTC),
    )
    msgs_2 = director.build_group_messages(
        conversation_id="grp:tea",
        group_title="港区夜茶",
        speaker=PERSONA_BY_ID["belfast"],
        member_personas=members_3,
        history=[{"role": "user", "content": "莫斯科：热茶好了吗"}],
        pending_user_texts=["第二轮话题"],
        relationships=REL_MAP,
        status_snapshot=director.schedule.snapshot("belfast", DEEP_NIGHT_UTC, was_addressed=True),
    )
    # Independent character in the same group gets its own prefix cache slot.
    msgs_ulrich = director.build_group_messages(
        conversation_id="grp:tea",
        group_title="港区夜茶",
        speaker=PERSONA_BY_ID["ulrich"],
        member_personas=members_3,
        history=[],
        pending_user_texts=["第二轮话题"],
        relationships=REL_MAP,
        status_snapshot=director.schedule.snapshot("ulrich", DAYTIME_UTC),
    )

    assert msgs_1[0] == msgs_2[0]  # byte-identical cached static prefix across turns
    assert msgs_1[0] != msgs_ulrich[0]  # per-character isolated prefix
    assert cache.stats() == {"entries": 2, "hits": 1, "misses": 2}
    # Dynamic context (schedule + relationships) lives after the static prefix.
    assert "当前作息状态" in msgs_2[1]["content"]
    assert "群内熟人关系参考" in msgs_2[1]["content"]

    # Adding a 4th member changes the roster hash -> cache miss + updated prefix.
    members_4 = [*members_3, PERSONA_BY_ID["kearsarge"]]
    msgs_3 = director.build_group_messages(
        conversation_id="grp:tea",
        group_title="港区夜茶",
        speaker=PERSONA_BY_ID["belfast"],
        member_personas=members_4,
        history=[],
        pending_user_texts=["欢迎奇尔沙治"],
        relationships=REL_MAP,
    )
    assert "奇尔沙治" in msgs_3[0]["content"]
    assert cache.stats()["misses"] == 3


class _SimulatedGroupGateway:
    """Multi-turn scripted gateway exercising banter, filler, near-duplicate, and SKIP replies."""

    def __init__(self, script: dict[str, list[str]]) -> None:
        self.script = {k: list(v) for k, v in script.items()}
        self.calls: list[dict[str, Any]] = []

    async def complete(
        self,
        *,
        messages: Sequence[Mapping[str, str]],
        metadata: Mapping[str, str] | None = None,
        max_tokens: int | None = None,
        model: str | None = None,
    ) -> str:
        del max_tokens, model
        speaker_id = str((metadata or {}).get("speaker_id", ""))
        self.calls.append({"speaker_id": speaker_id, "messages": [dict(m) for m in messages]})
        queue = self.script.get(speaker_id)
        if queue:
            return queue.pop(0)
        return "SKIP"

    async def aclose(self) -> None:
        return None


def test_multi_round_five_character_group_simulation_no_loop_no_spam_no_repetition(
    tmp_path: Path,
) -> None:
    """Simulate 6 rounds in a 5-character group verifying bounded steps, zero filler, zero clones."""
    store = JuusStore(
        str(tmp_path / "group_sim.sqlite3"),
        default_settings={"debounce_ms": 0, "typing_ms_per_char": 0.0},
    )
    schedule = ScheduleEngine(seed_salt="juus-v0.5", tz_name="UTC")
    director = RuleBasedGroupDirector(schedule_engine=schedule)
    gateway = _SimulatedGroupGateway(
        {
            "moskva": [
                "<bubble>外面风这么大，贝法快端热茶过来。</bubble>",
                "<bubble>同意楼上</bubble><bubble>顺手把热汤也热一下吧。</bubble>",
                "<bubble>今晚值班框架我先兜底。</bubble>",
                "SKIP",
            ],
            "belfast": [
                "<bubble>红茶刚沏好，企业你也歇会儿。</bubble>",
                "<bubble>+1</bubble>",  # pure filler -> dropped silently!
                "<bubble>红茶刚沏好，企业你也歇会儿吧。</bubble>",  # >=0.55 duplicate -> dropped!
                "<bubble>晚餐的汤已经装进保温壶了。</bubble>",
            ],
            "enterprise": [
                "<bubble>刚结束演习简报，先喝口黑咖啡。</bubble>",
                "<bubble>奇尔沙治那边的数据我看过了。</bubble>",
                "SKIP",
            ],
            "kearsarge": [
                "<bubble>已记录今日效率曲线，建议休整十分钟。</bubble>",
                "<bubble>总结一下大家的讨论</bubble><bubble>挂机队列现在运行平稳。</bubble>",
                "<bubble>胡滕的黑胶清单已经归档。</bubble>",
            ],
            "ulrich": [
                "<bubble>太吵了。</bubble><bubble>我放张慢一点的黑胶。</bubble>",
                "SKIP",
                "<bubble>喝完水就去睡，别硬耗。</bubble>",
            ],
        }
    )
    engine = ChatEngine(
        store=store,
        gateway=gateway,
        director=director,
        schedule_engine=schedule,
        clock=lambda: DAYTIME_UTC,
    )

    async def scenario() -> None:
        try:
            group = store.create_group_conversation(
                title="五舰娘大客厅",
                character_ids=["belfast", "enterprise", "ulrich", "kearsarge", "moskva"],
            )
            group_id = group["id"]

            prompts = [
                "今晚外面好冷，风吹得人想喝热茶",
                "@莫斯科 @贝法 晚饭吃什么好",
                "帮我看看挂机数据和效率排期有没有异常",
                "@企业 今天演习累不累",
                "好安静，@胡滕 放首歌吧",
                "大家都辛苦了，早点休息",
            ]

            for user_text in prompts:
                _, outcome = await engine.send_and_wait(
                    conversation_id=group_id, content=user_text, debounce_ms_override=0
                )
                assert outcome is not None
                assert outcome.status in {"completed", "skipped"}
                # Hard bound: never more than 3 speakers in any single user turn!
                speakers_in_turn = list(
                    dict.fromkeys(msg["sender_id"] for msg in outcome.assistant_messages)
                )
                assert len(speakers_in_turn) <= 3

            history = store.list_messages(group_id, limit=100)["messages"]
            char_msgs = [m for m in history if m["sender_type"] == "character"]
            assert len(char_msgs) >= 5

            # Zero filler clichés leaked into persisted history.
            for msg in char_msgs:
                assert not is_group_filler(msg["content"]), f"filler leaked: {msg['content']}"

            # Zero adjacent/recent colliding bubbles (>= 0.55) leaked into persisted history.
            for idx, msg in enumerate(char_msgs):
                window = char_msgs[max(0, idx - 6) : idx]
                for prev in window:
                    sim = compute_text_similarity(msg["content"], prev["content"])
                    assert sim < 0.55, (
                        f"duplicate leaked ({sim:.2f}): {msg['content']} vs {prev['content']}"
                    )

            # Prompt prefix cache recorded hits across rounds.
            assert director.prefix_cache.stats()["hits"] >= 1

            # Lightweight inter-character relationships tracked actual follow-up interactions.
            rels = store.list_relationships()
            assert any(r["interaction_count"] >= 1 for r in rels)
        finally:
            await engine.shutdown()
            store.close()

    asyncio.run(scenario())
