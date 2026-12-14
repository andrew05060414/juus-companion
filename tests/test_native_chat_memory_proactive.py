"""Long-term recall (#21) and the proactive delivery ledger (#19, #20).

Every message here is invented; the model is always a local fake.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

import pytest

from prototypes.native_chat.proactive import (
    OutboxStore,
    ProactiveError,
    ProactiveRules,
    ProactiveScheduler,
)
from prototypes.native_chat.run import build_engine
from prototypes.shared.model_gateway import ModelGatewayError, OpenAICompatibleGateway

ULRICH = {"character_id": "ulrich", "model_id": "sonnet"}
FACT = "我周五有一场虚构的考试"


class FakeModel:
    def __init__(self) -> None:
        self.prompts: list[list[str]] = []
        self.failures = 0

    def complete(self, _gateway, *, messages, metadata) -> str:
        self.prompts.append([item["content"] for item in messages])
        if self.failures:
            self.failures -= 1
            raise ModelGatewayError("model gateway request failed: timed out")
        if metadata.get("origin") == "proactive":
            return "<bubble>在忙吗？</bubble>"
        return "<bubble>嗯。</bubble>"


@pytest.fixture
def model(monkeypatch):
    for name in ("JUUS_GEMINI_BASE_URL", "JUUS_SONNET_BASE_URL", "NINEROUTER_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JUUS_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    fake = FakeModel()
    monkeypatch.setattr(
        OpenAICompatibleGateway,
        "complete",
        lambda gateway, **kwargs: fake.complete(gateway, **kwargs),
    )
    return fake


def chat_with_filler(engine, turns: int = 8, **lane) -> None:
    for index in range(turns):
        engine.send(**(lane or ULRICH), user_text=f"第{index}条闲聊")


# -- memory -----------------------------------------------------------------


def test_fact_older_than_the_window_is_recalled_after_a_restart(model, tmp_path):
    engine = build_engine(root=tmp_path)
    engine.send(**ULRICH, user_text=FACT)
    fact_id = engine.history(**ULRICH)[0]["id"]
    chat_with_filler(engine)

    restarted = build_engine(root=tmp_path)
    reply = restarted.send(**ULRICH, user_text="还记得我考试是哪天吗")

    prompt = model.prompts[-1]
    assert not any(item == FACT for item in prompt)  # out of the 14-message window
    assert any(FACT in item for item in prompt)  # but back as a recalled memory
    assert [hit.source_id for hit in reply.recalled] == [fact_id]


def test_memory_can_be_turned_off(model, tmp_path):
    engine = build_engine(root=tmp_path)
    engine.send(**ULRICH, user_text=FACT)
    chat_with_filler(engine)
    reply = engine.send(**ULRICH, user_text="还记得我考试是哪天吗", include_memory=False)
    assert reply.recalled == ()
    assert not any(FACT in item for item in model.prompts[-1])


def test_unrelated_question_recalls_nothing(model, tmp_path):
    engine = build_engine(root=tmp_path)
    engine.send(**ULRICH, user_text=FACT)
    chat_with_filler(engine)
    assert engine.send(**ULRICH, user_text="晚饭吃什么好").recalled == ()


def test_one_characters_memory_does_not_reach_another(model, tmp_path):
    engine = build_engine(root=tmp_path)
    engine.send(**ULRICH, user_text=FACT)
    chat_with_filler(engine)
    belfast = {"character_id": "belfast", "model_id": "sonnet"}
    chat_with_filler(engine, **belfast)
    assert engine.send(**belfast, user_text="还记得我考试是哪天吗").recalled == ()


# -- proactive ----------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now


def make_scheduler(root, clock, **rules):
    engine = build_engine(root=root)
    store = OutboxStore(root / "data" / "native-chat.sqlite3")
    return ProactiveScheduler(
        engine=engine,
        store=store,
        rules=ProactiveRules(**rules),
        local_tz=timezone.utc,
        clock=clock,
    )


def schedule(scheduler, key="k1", **extra):
    return scheduler.schedule(request_key=key, trigger_type="greeting", **ULRICH, **extra)


def test_proactive_is_off_until_turned_on(model, tmp_path):
    scheduler = make_scheduler(tmp_path, Clock())
    assert scheduler.settings()["enabled"]["ulrich"] is False
    with pytest.raises(ProactiveError):
        schedule(scheduler)


def test_due_message_is_delivered_once_and_survives_a_restart(model, tmp_path):
    clock = Clock()
    scheduler = make_scheduler(tmp_path, clock)
    scheduler.set_enabled("ulrich", True)
    job = schedule(scheduler)
    assert schedule(scheduler)["id"] == job["id"]  # same request key, same job

    assert [item["state"] for item in scheduler.tick()] == ["ready"]
    assert scheduler.tick() == []

    restarted = make_scheduler(tmp_path, clock)
    saved = restarted.engine.history(**ULRICH)
    assert [row["content"] for row in saved] == ["<bubble>在忙吗？</bubble>"]
    first = restarted.hand_out()
    assert [item["message_id"] for item in first] == [saved[0]["id"]]
    assert restarted.hand_out() == first  # not confirmed yet: handed out again

    assert restarted.ack([saved[0]["id"]]) == 1
    assert restarted.hand_out() == []
    assert restarted.ack([saved[0]["id"]]) == 0
    assert len(model.prompts) == 1


def test_failed_model_call_is_retried_with_backoff_then_gives_up(model, tmp_path):
    clock = Clock()
    scheduler = make_scheduler(tmp_path, clock)
    scheduler.set_enabled("ulrich", True)
    schedule(scheduler)

    model.failures = 1
    assert scheduler.tick()[0]["state"] == "scheduled"
    assert scheduler.tick() == []  # waiting for the retry time
    clock.now += timedelta(seconds=31)
    assert scheduler.tick()[0]["state"] == "ready"
    assert len(scheduler.engine.history(**ULRICH)) == 1

    schedule(scheduler, key="k2")
    model.failures = 3
    states = []
    for _ in range(3):
        states += [job["state"] for job in scheduler.tick()]
        clock.now += timedelta(minutes=5)
    assert states == ["scheduled", "scheduled", "failed"]
    assert len(scheduler.engine.history(**ULRICH)) == 1


def test_job_scheduled_before_a_crash_runs_after_restart(model, tmp_path):
    clock = Clock()
    scheduler = make_scheduler(tmp_path, clock)
    scheduler.set_enabled("ulrich", True)
    schedule(scheduler, delay_seconds=60)
    assert scheduler.tick() == []

    clock.now += timedelta(seconds=61)
    restarted = make_scheduler(tmp_path, clock)
    assert [job["state"] for job in restarted.tick()] == ["ready"]
    assert len(make_scheduler(tmp_path, clock).engine.history(**ULRICH)) == 1


def test_quiet_hours_drop_greetings_and_hold_reminders(model, tmp_path):
    clock = Clock()
    clock.now = clock.now.replace(hour=23)
    scheduler = make_scheduler(tmp_path, clock, quiet_start=time(22), quiet_end=time(8))
    scheduler.set_enabled("ulrich", True)
    schedule(scheduler)
    scheduler.schedule(request_key="r1", trigger_type="reminder", note="虚构的牙医预约", **ULRICH)

    assert [(job["state"], job["last_error"]) for job in scheduler.tick()] == [
        ("skipped", "免打扰时段"),
        ("scheduled", "免打扰，延后"),
    ]
    assert model.prompts == []

    clock.now = clock.now.replace(hour=8) + timedelta(days=1)
    assert [job["state"] for job in scheduler.tick()] == ["ready"]
    assert any("虚构的牙医预约" in item for item in model.prompts[-1])


def test_daily_cap_and_turning_off_stop_greetings(model, tmp_path):
    clock = Clock()
    scheduler = make_scheduler(tmp_path, clock, daily_cap=1)
    scheduler.set_enabled("ulrich", True)
    schedule(scheduler, key="a")
    schedule(scheduler, key="b")
    assert [job["state"] for job in scheduler.tick()] == ["ready", "skipped"]

    clock.now += timedelta(days=1)
    schedule(scheduler, key="c")
    scheduler.set_enabled("ulrich", False)
    assert [job["last_error"] for job in scheduler.tick()] == ["主动发言已关闭"]
    assert len(model.prompts) == 1


def test_stale_greeting_after_long_downtime_is_dropped(model, tmp_path):
    clock = Clock()
    scheduler = make_scheduler(tmp_path, clock)
    scheduler.set_enabled("ulrich", True)
    schedule(scheduler)
    clock.now += timedelta(hours=3)
    assert scheduler.tick()[0]["last_error"] == "错过时间太久"


def test_ledger_write_failure_still_counts_against_the_attempt_limit(model, tmp_path):
    clock = Clock()
    scheduler = make_scheduler(tmp_path, clock)
    scheduler.set_enabled("ulrich", True)
    schedule(scheduler)

    def broken(*_args, **_kwargs):
        raise RuntimeError("主动发言记录无法读写：database is locked")

    scheduler.store.mark_ready = broken
    for _ in range(10):
        scheduler.tick()
        clock.now += timedelta(minutes=5)
    assert len(model.prompts) == 3
    assert scheduler.store.recent()[0]["state"] == "failed"


def test_retry_after_a_proactive_message_does_not_store_the_message_twice(model, tmp_path):
    clock = Clock()
    scheduler = make_scheduler(tmp_path, clock)
    engine = scheduler.engine
    model.failures = 1
    with pytest.raises(ModelGatewayError):
        engine.send(**ULRICH, user_text="在吗")
    scheduler.set_enabled("ulrich", True)
    schedule(scheduler)
    assert scheduler.tick()[0]["state"] == "ready"

    engine.send(**ULRICH, user_text="在吗")
    assert model.prompts[-1].count("在吗") == 1
    saved = build_engine(root=tmp_path).history(**ULRICH)
    assert [(row["role"], row["id"][:2]) for row in saved] == [
        ("user", "u-"),
        ("assistant", "p-"),
        ("assistant", "a-"),
    ]


def test_recalled_memory_is_dated_in_local_time():
    from prototypes.native_chat.memory import MemoryHit, memory_block

    at = "2026-12-12T03:30:00+00:00"
    local_day = datetime.fromisoformat(at).astimezone().date().isoformat()
    assert f"（{local_day}）" in memory_block([MemoryHit("u-1", at, "虚构", ("虚构",))])
