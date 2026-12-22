"""Unit and API tests for anti-spam proactive bubbling, exponential backoff, ntfy, and ledger."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from juus_server.app import create_app
from juus_server.chat_engine import EventHub
from juus_server.config import Settings
from juus_server.proactive import (
    MAX_CONSECUTIVE_UNANSWERED,
    ProactiveEngine,
    ProactiveTrigger,
    compute_backoff_cooldown_minutes,
    evaluate_proactive_eligibility,
    is_in_dnd_window,
)
from juus_server.push import DeliveryDispatcher, NtfyPushClient, PushPayload
from juus_server.schedule import ScheduleEngine
from juus_server.store import JuusStore, StoreError
from test_chat_engine_and_api import RecordingFakeGateway, asgi_client


def test_dnd_window_and_exponential_backoff_math() -> None:
    # Overnight wrap DND (23:00 -> 08:00).
    assert is_in_dnd_window(datetime(2026, 12, 18, 23, 30, tzinfo=timezone.utc), "23:00", "08:00")
    assert is_in_dnd_window(datetime(2026, 12, 18, 7, 59, tzinfo=timezone.utc), "23:00", "08:00")
    assert not is_in_dnd_window(datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc), "23:00", "08:00")
    assert not is_in_dnd_window(
        datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc), "23:00", "08:00"
    )
    # Same-day DND (13:00 -> 14:30) and disabled DND (00:00 -> 00:00).
    assert is_in_dnd_window(datetime(2026, 12, 18, 13, 15, tzinfo=timezone.utc), "13:00", "14:30")
    assert not is_in_dnd_window(
        datetime(2026, 12, 18, 14, 30, tzinfo=timezone.utc), "13:00", "14:30"
    )
    assert not is_in_dnd_window(datetime(2026, 12, 18, 3, 0, tzinfo=timezone.utc), "00:00", "00:00")

    # Cooldown scales strictly as base * 2^unanswered.
    assert compute_backoff_cooldown_minutes(60, 0) == 60
    assert compute_backoff_cooldown_minutes(60, 1) == 120
    assert compute_backoff_cooldown_minutes(60, 2) == 240
    assert compute_backoff_cooldown_minutes(60, 3) == 480


def test_proactive_eligibility_blocks_non_companion_alarms_dnd_sleep_toggle_and_daily_cap() -> None:
    schedule = ScheduleEngine(seed_salt="juus-v0.5", tz_name="UTC")
    daytime = datetime(2026, 12, 18, 16, 0, tzinfo=timezone.utc)
    awake_snap = schedule.snapshot("belfast", daytime)
    assert not awake_snap.is_sleeping

    base_cfg = {
        "enabled": True,
        "daily_limit": 2,
        "base_cooldown_minutes": 60,
        "dnd_start": "23:00",
        "dnd_end": "08:00",
        "allowed_reasons": ["idle_game_event", "weather_change", "light_greeting", "juus_moment"],
    }
    fresh_state = {
        "consecutive_unanswered": 0,
        "daily_date": "2026-12-18",
        "daily_sent_count": 0,
        "last_proactive_at": None,
    }

    # Hard alarm / main-assistant calendar reminder is explicitly rejected.
    for forbidden in ("alarm", "calendar_reminder", "hard_reminder"):
        dec = evaluate_proactive_eligibility(
            config=base_cfg,
            state=fresh_state,
            reason=forbidden,
            detail="7点起床闹钟",
            local_now=daytime,
            status_snapshot=awake_snap,
        )
        assert not dec.allowed
        assert dec.block_reason == "non_companion_reason"

    # Character toggle off.
    dec_disabled = evaluate_proactive_eligibility(
        config={**base_cfg, "enabled": False},
        state=fresh_state,
        reason="weather_change",
        detail="傍晚降温",
        local_now=daytime,
        status_snapshot=awake_snap,
    )
    assert dec_disabled.block_reason == "character_disabled"

    # DND window blocks even if character is awake (e.g. Ulrich at 23:30 UTC).
    ulrich_late = datetime(2026, 12, 18, 23, 30, tzinfo=timezone.utc)
    dec_dnd = evaluate_proactive_eligibility(
        config=base_cfg,
        state=fresh_state,
        reason="light_greeting",
        detail="夜深了",
        local_now=ulrich_late,
        status_snapshot=schedule.snapshot("ulrich", ulrich_late),
    )
    assert dec_dnd.block_reason == "dnd_window"

    # Sleeping character won't proactively ping even with DND disabled.
    night_time = datetime(2026, 12, 18, 3, 30, tzinfo=timezone.utc)
    dec_sleep = evaluate_proactive_eligibility(
        config={**base_cfg, "dnd_start": "00:00", "dnd_end": "00:00"},
        state=fresh_state,
        reason="light_greeting",
        detail="早安",
        local_now=night_time,
        status_snapshot=schedule.snapshot("belfast", night_time),
    )
    assert dec_sleep.block_reason == "character_sleeping"

    # Daily cap blocks once daily_sent_count == daily_limit.
    dec_cap = evaluate_proactive_eligibility(
        config=base_cfg,
        state={**fresh_state, "daily_sent_count": 2},
        reason="juus_moment",
        detail="新动态",
        local_now=daytime,
        status_snapshot=awake_snap,
    )
    assert dec_cap.block_reason == "daily_limit_reached"


def test_proactive_exponential_backoff_four_unanswered_auto_silence_skip_and_reset(
    tmp_path: Path,
) -> None:
    store = JuusStore(
        str(tmp_path / "proactive.sqlite3"),
        default_settings={"debounce_ms": 0, "typing_ms_per_char": 0.0},
    )
    # Configure short base cooldown (30m), higher daily limit (10), and no DND to test pure backoff.
    store.update_proactive_config(
        "belfast",
        {
            "daily_limit": 10,
            "base_cooldown_minutes": 30,
            "dnd_start": "00:00",
            "dnd_end": "00:00",
        },
    )
    schedule = ScheduleEngine(seed_salt="juus-v0.5", tz_name="UTC")

    sent_push_requests: list[dict[str, Any]] = []

    def ntfy_handler(request: httpx.Request) -> httpx.Response:
        sent_push_requests.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(200, json={"id": "ntfy-ok"})

    push_client = NtfyPushClient(
        base_url="https://ntfy.example.invalid",
        topic="juus-local-test",
        token="test-only-not-a-secret",
        transport=httpx.MockTransport(ntfy_handler),
    )
    dispatcher = DeliveryDispatcher(store=store, push_client=push_client)
    gateway = RecordingFakeGateway(responses={"belfast": "<bubble>委托刚收尾，油料充足。</bubble>"})
    current_time = [datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)]
    proactive = ProactiveEngine(
        store=store,
        gateway=gateway,
        schedule_engine=schedule,
        dispatcher=dispatcher,
        event_hub=EventHub(),
        clock=lambda: current_time[0],
    )

    async def scenario() -> None:
        try:
            # 0) SKIP path: model outputs SKIP -> no message, no unanswered increment, no push.
            gateway.responses["belfast"] = "SKIP"
            skipped = await proactive.trigger(
                ProactiveTrigger(
                    character_id="belfast",
                    reason="weather_change",
                    detail="微风转晴",
                )
            )
            assert skipped.status == "skipped"
            assert store.get_proactive_state("belfast")["consecutive_unanswered"] == 0
            assert len(sent_push_requests) == 0

            # Restore real reply for the 4-step exponential backoff sequence.
            gateway.responses["belfast"] = "<bubble>委托刚收尾，油料充足。</bubble>"

            # 1st proactive sent at T=10:00 -> unanswered=1, next cooldown = 30 * 2^1 = 60m.
            r1 = await proactive.trigger(
                ProactiveTrigger("belfast", "idle_game_event", "远征委托完成")
            )
            assert r1.status == "sent"
            assert len(r1.deliveries) == 1
            assert r1.deliveries[0]["status"] == "pushed"
            assert store.get_proactive_state("belfast")["consecutive_unanswered"] == 1
            # Privacy check: ntfy wake-up payload does NOT leak message content!
            assert "油料充足" not in sent_push_requests[-1]["body"]["message"]
            assert sent_push_requests[-1]["auth"] == "Bearer test-only-not-a-secret"

            # T + 59m is still in 60m backoff -> blocked!
            current_time[0] += timedelta(minutes=59)
            r1_early = await proactive.trigger(
                ProactiveTrigger("belfast", "weather_change", "降温了")
            )
            assert r1_early.status == "blocked"
            assert r1_early.decision.block_reason == "cooldown_backoff"
            assert r1_early.decision.effective_cooldown_minutes == 60

            # 2nd proactive at T + 60m (11:00) -> unanswered=2, next cooldown = 30 * 2^2 = 120m.
            current_time[0] += timedelta(minutes=1)
            r2 = await proactive.trigger(
                ProactiveTrigger("belfast", "weather_change", "傍晚有阵雨")
            )
            assert r2.status == "sent"
            assert store.get_proactive_state("belfast")["consecutive_unanswered"] == 2

            # T + 119m blocked; T + 120m (13:00) allowed -> unanswered=3, next cooldown = 240m.
            current_time[0] += timedelta(minutes=119)
            r2_early = await proactive.trigger(
                ProactiveTrigger("belfast", "juus_moment", "港区晚茶动态")
            )
            assert r2_early.status == "blocked"
            assert r2_early.decision.effective_cooldown_minutes == 120

            current_time[0] += timedelta(minutes=1)
            r3 = await proactive.trigger(ProactiveTrigger("belfast", "juus_moment", "港区晚茶动态"))
            assert r3.status == "sent"
            assert store.get_proactive_state("belfast")["consecutive_unanswered"] == 3

            # 4th proactive after 240m (17:00) -> unanswered=4 -> auto-silenced!
            current_time[0] += timedelta(minutes=240)
            r4 = await proactive.trigger(ProactiveTrigger("belfast", "light_greeting", "忙完了吗"))
            assert r4.status == "sent"
            state_after_4 = store.get_proactive_state("belfast")
            assert state_after_4["consecutive_unanswered"] == MAX_CONSECUTIVE_UNANSWERED
            assert state_after_4["silenced_at"] is not None

            # Even 2 days later, character stays auto-silenced until commander replies!
            current_time[0] += timedelta(days=2)
            r5_silenced = await proactive.trigger(
                ProactiveTrigger("belfast", "light_greeting", "好久不见")
            )
            assert r5_silenced.status == "blocked"
            assert r5_silenced.decision.block_reason == "auto_silenced_unanswered"

            # Commander replies -> resets unanswered count & lifts silence!
            store.record_user_reply_for_proactive(
                ["belfast"], replied_at=current_time[0].isoformat()
            )
            state_reset = store.get_proactive_state("belfast")
            assert state_reset["consecutive_unanswered"] == 0
            assert state_reset["silenced_at"] is None

            r6_resumed = await proactive.trigger(
                ProactiveTrigger("belfast", "idle_game_event", "演习次数满了")
            )
            assert r6_resumed.status == "sent"
        finally:
            await dispatcher.aclose()
            store.close()

    asyncio.run(scenario())


def test_ntfy_client_refuses_redirects_and_ledger_cursor_catchup_ack_persists_across_restart(
    tmp_path: Path,
) -> None:
    fail_mode = {"fail": True}

    def flaky_ntfy(request: httpx.Request) -> httpx.Response:
        del request
        if fail_mode["fail"]:
            return httpx.Response(302, headers={"Location": "https://redirect.example.invalid"})
        return httpx.Response(200, json={"ok": True})

    fixed_now = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
    settings = Settings(
        environment="test",
        model_base_url="https://gateway.invalid/v1",
        model_api_key="test-only-not-a-secret",
        model_name="fictional-model",
        database_url=f"sqlite:///{(tmp_path / 'ledger.sqlite3').as_posix()}",
        avatars_dir=(tmp_path / "avatars").as_posix(),
        debounce_ms=0,
        typing_ms_per_char=0.0,
        timezone="UTC",
    )

    async def scenario() -> None:
        # Step 1: Verify NtfyPushClient rejects 302 redirects (follow_redirects=False).
        push1 = NtfyPushClient(
            base_url="https://ntfy.example.invalid",
            topic="juus-test",
            transport=httpx.MockTransport(flaky_ntfy),
        )
        direct_res = await push1.send_wakeup(
            PushPayload("dlv:1", "dm:belfast", "msg:1", "belfast", "贝尔法斯特")
        )
        assert direct_res.delivered is False
        assert direct_res.status_code == 302

        # Step 2: Run FastAPI app, trigger proactive messages while ntfy fails -> ledger records 'failed'.
        app1 = create_app(
            settings=settings,
            gateway=RecordingFakeGateway(
                responses={
                    "belfast": "<bubble>第一条气泡。</bubble><bubble>第二条气泡。</bubble>",
                    "moskva": "<bubble>莫斯科这边下雪了。</bubble>",
                }
            ),
            push_client=push1,
            clock=lambda: fixed_now,
        )
        async with asgi_client(app1) as client1:
            t1 = await client1.post(
                "/api/v1/proactive/trigger",
                json={
                    "character_id": "belfast",
                    "reason": "weather_change",
                    "detail": "起风降温",
                    "device_id": "fold7",
                },
            )
            assert t1.status_code == 200
            assert t1.json()["status"] == "sent"
            assert len(t1.json()["deliveries"]) == 2
            assert all(d["status"] == "failed" for d in t1.json()["deliveries"])

            t2 = await client1.post(
                "/api/v1/proactive/trigger",
                json={
                    "character_id": "moskva",
                    "reason": "juus_moment",
                    "detail": "发了雪景动态",
                    "device_id": "fold7",
                },
            )
            assert t2.status_code == 200
            assert len(t2.json()["deliveries"]) == 1

            # Step 3: ntfy recovers -> retry endpoint succeeds and marks all 3 entries 'pushed'.
            fail_mode["fail"] = False
            retry = await client1.post("/api/v1/deliveries/retry", json={"device_id": "fold7"})
            assert retry.status_code == 200
            assert retry.json()["succeeded"] == 3
            assert retry.json()["failed"] == 0

        # Step 4: Restart app on the same SQLite DB; offline client catches up by cursor and ACKs!
        app2 = create_app(
            settings=settings,
            gateway=RecordingFakeGateway(),
            clock=lambda: fixed_now,
        )
        async with asgi_client(app2) as client2:
            page1 = (await client2.get("/api/v1/deliveries?device_id=fold7&limit=2")).json()
            assert len(page1["items"]) == 2
            assert page1["pending_count"] == 3
            assert page1["items"][0]["message"]["content"] == "第一条气泡。"
            assert page1["items"][1]["message"]["content"] == "第二条气泡。"

            # Reading does not auto-ACK; ACK page 1 idempotently without skipping page 2.
            first_dlv_id = page1["items"][0]["delivery"]["id"]
            ack1_first = (
                await client2.put(f"/api/v1/deliveries/{first_dlv_id}/ack?device_id=fold7")
            ).json()
            ack1_second = (
                await client2.put(f"/api/v1/deliveries/{first_dlv_id}/ack?device_id=fold7")
            ).json()
            assert ack1_first["status"] == "acked"
            assert ack1_second["acked_at"] == ack1_first["acked_at"]

            # Cursor continuation reads item 3 cleanly even after item 1 was ACKed.
            page2 = (
                await client2.get(
                    f"/api/v1/deliveries?device_id=fold7&after={page1['next_cursor']}&limit=2"
                )
            ).json()
            assert len(page2["items"]) == 1
            assert page2["items"][0]["message"]["content"] == "莫斯科这边下雪了。"

            # Batch ACK up_to_seq clears all remaining unacked deliveries.
            batch_ack = (
                await client2.post(
                    "/api/v1/deliveries/ack",
                    json={"device_id": "fold7", "up_to_seq": int(page2["next_cursor"])},
                )
            ).json()
            assert batch_ack["pending_count"] == 0
            assert len(batch_ack["acked_ids"]) == 2

            final_sync = (await client2.get("/api/v1/deliveries?device_id=fold7")).json()
            assert final_sync["items"] == []
            assert final_sync["pending_count"] == 0

    asyncio.run(scenario())


def test_proactive_trigger_rejects_conversation_the_character_is_not_in(tmp_path: Path) -> None:
    """A ship can only message first in chats she belongs to."""
    store = JuusStore((tmp_path / "membership.sqlite3").as_posix())
    gateway = RecordingFakeGateway()
    dispatcher = DeliveryDispatcher(
        store=store, push_client=NtfyPushClient(base_url="", topic="", token="")
    )
    now = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
    engine = ProactiveEngine(
        store=store,
        gateway=gateway,
        schedule_engine=ScheduleEngine(seed_salt="juus-v0.5", tz_name="UTC"),
        dispatcher=dispatcher,
        event_hub=EventHub(),
        clock=lambda: now,
    )
    group = store.create_group_conversation(title="小群", character_ids=["enterprise", "ulrich"])

    async def scenario() -> None:
        try:
            state_before = store.get_proactive_state("belfast")
            for conversation_id in ("dm:enterprise", group["id"]):
                with pytest.raises(StoreError):
                    await engine.trigger(
                        ProactiveTrigger(
                            "belfast", "weather_change", "降温了", conversation_id=conversation_id
                        )
                    )
                assert store.get_recent_messages(conversation_id, limit=10) == []
            assert store.get_proactive_state("belfast") == state_before
        finally:
            await dispatcher.aclose()
            store.close()

    asyncio.run(scenario())
