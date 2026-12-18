"""Unit tests for deterministic pseudo-random character schedules and contextual status notes."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from pathlib import Path

from juus_server.app import create_app
from juus_server.config import Settings
from juus_server.personas import INITIAL_PERSONAS
from juus_server.schedule import (
    ScheduleEngine,
    format_schedule_prompt_note,
    generate_daily_schedule,
    resolve_timezone,
)
from test_chat_engine_and_api import RecordingFakeGateway, asgi_client


def test_daily_schedule_is_deterministic_across_instances_and_gap_free() -> None:
    target = date(2026, 12, 18)
    for persona in INITIAL_PERSONAS:
        blocks_a = generate_daily_schedule(persona.id, target, seed_salt="juus-v0.5")
        blocks_b = generate_daily_schedule(persona.id, target, seed_salt="juus-v0.5")
        assert blocks_a == blocks_b
        assert blocks_a[0].start_minute == 0
        assert blocks_a[-1].end_minute == 1440
        for prev_block, next_block in zip(blocks_a, blocks_a[1:], strict=False):
            assert prev_block.end_minute == next_block.start_minute
            assert prev_block.start_minute < prev_block.end_minute

        kinds = {block.kind for block in blocks_a}
        assert {"sleep", "wake_up", "busy", "free", "wind_down"} <= kinds

    # Different dates yield natural day-to-day variation for the same character.
    days = [generate_daily_schedule("belfast", date(2026, 12, d)) for d in range(1, 15)]
    wake_starts = {next(b.start_minute for b in blocks if b.kind == "wake_up") for blocks in days}
    assert len(wake_starts) > 1


def test_night_owl_schedule_handles_cross_midnight_sleep_and_transitions() -> None:
    engine = ScheduleEngine(seed_salt="juus-v0.5", tz_name="Asia/Shanghai")
    tz = resolve_timezone("Asia/Shanghai")
    day = date(2026, 12, 18)
    blocks = engine.daily_blocks("ulrich", day)

    # Ulrich sleeps after midnight, so 00:15 is still wind_down carry-over, while 03:30 is sleep.
    early_night = engine.snapshot("ulrich", datetime(2026, 12, 18, 0, 15, tzinfo=tz))
    assert early_night.block.kind == "wind_down"
    assert early_night.is_sleeping is False

    deep_sleep_silent = engine.snapshot(
        "ulrich", datetime(2026, 12, 18, 3, 30, tzinfo=tz), was_addressed=False
    )
    assert deep_sleep_silent.is_sleeping is True
    assert deep_sleep_silent.transition_tag == "sleeping"

    woken = engine.snapshot("ulrich", datetime(2026, 12, 18, 3, 30, tzinfo=tz), was_addressed=True)
    assert woken.is_sleeping is True
    assert woken.transition_tag == "woken_by_message"
    assert "吵醒" in woken.note

    # Locate the first free block right after a busy block to verify "just_finished_busy".
    post_busy = next(
        curr
        for prev, curr in zip(blocks, blocks[1:], strict=False)
        if prev.kind == "busy" and curr.kind == "free"
    )
    just_finished_dt = datetime(
        2026,
        12,
        18,
        (post_busy.start_minute + 10) // 60,
        (post_busy.start_minute + 10) % 60,
        tzinfo=tz,
    )
    snap_finished = engine.snapshot("ulrich", just_finished_dt)
    assert snap_finished.transition_tag == "just_finished_busy"
    assert "刚忙完" in snap_finished.note
    prompt_note = format_schedule_prompt_note(snap_finished)
    assert "当前作息状态" in prompt_note
    assert "饥饿" not in prompt_note


def test_schedule_api_and_direct_prompt_status_injection(tmp_path: Path) -> None:
    fixed_time = datetime(2026, 12, 18, 3, 20, tzinfo=timezone.utc)  # Belfast sleeps at 03:20 UTC
    gateway = RecordingFakeGateway(responses={"belfast": "<bubble>嗯……刚醒，怎么了？</bubble>"})
    settings = Settings(
        environment="test",
        model_base_url="https://gateway.invalid/v1",
        model_api_key="test-only-not-a-secret",
        model_name="fictional-model",
        database_url=f"sqlite:///{(tmp_path / 'schedule.sqlite3').as_posix()}",
        avatars_dir=(tmp_path / "avatars").as_posix(),
        debounce_ms=0,
        typing_ms_per_char=0.0,
        timezone="UTC",
        schedule_seed="juus-v0.5",
    )
    app = create_app(settings=settings, gateway=gateway, clock=lambda: fixed_time)

    async def scenario() -> None:
        async with asgi_client(app) as client:
            sched = await client.get("/api/v1/characters/belfast/schedule")
            assert sched.status_code == 200
            body = sched.json()
            assert body["character_id"] == "belfast"
            assert body["current"]["is_sleeping"] is True
            assert body["blocks"][0]["start"] == "00:00"
            assert body["blocks"][-1]["end"] == "24:00"

            # Direct message while sleeping injects "吵醒" note without changing user prompt slot.
            sent = await client.post(
                "/api/v1/conversations/dm:belfast/messages?wait=true",
                json={"content": "睡了吗，有点事想问你"},
            )
            assert sent.status_code == 201
            sent_messages = gateway.calls[0]["messages"]
            assert any(
                msg["role"] == "system" and "刚被消息吵醒" in msg["content"]
                for msg in sent_messages
            )
            assert sent_messages[-2]["role"] == "user"
            assert sent_messages[-2]["content"] == "睡了吗，有点事想问你"

    asyncio.run(scenario())
