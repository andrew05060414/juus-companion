"""Chat history of the native prototype must survive restarts and failed replies.

Every message here is invented; the model is always a local fake.
"""

from __future__ import annotations

import pytest

from prototypes.native_chat.run import build_engine
from prototypes.shared.model_gateway import ModelGatewayError, OpenAICompatibleGateway

ULRICH = {"character_id": "ulrich", "model_id": "sonnet"}
HISTORY_FILE = "data/native-chat.sqlite3"


class FakeModel:
    def __init__(self) -> None:
        self.prompts: list[list[str]] = []
        self.failing = False

    def complete(self, _gateway, *, messages, metadata) -> str:
        self.prompts.append([item["content"] for item in messages])
        if self.failing:
            raise ModelGatewayError("model gateway request failed: timed out")
        return f"<bubble>记住了，{metadata['model_profile']}。</bubble>"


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


def rows(engine, **lane):
    return [(row["role"], row["content"]) for row in engine.history(**(lane or ULRICH))]


def test_history_and_context_survive_a_restart(model, tmp_path):
    first = build_engine(root=tmp_path)
    first.send(**ULRICH, user_text="我周五有一场虚构的考试")
    before = first.history(**ULRICH)

    restarted = build_engine(root=tmp_path)
    assert restarted.history(**ULRICH) == before
    assert [row["role"] for row in before] == ["user", "assistant"]

    restarted.send(**ULRICH, user_text="还记得是哪天吗")
    assert "我周五有一场虚构的考试" in model.prompts[-1]
    ids = [row["id"] for row in build_engine(root=tmp_path).history(**ULRICH)]
    assert len(ids) == len(set(ids)) == 4


def test_compare_saves_each_model_lane(model, tmp_path):
    build_engine(root=tmp_path).compare(character_id="belfast", user_text="晚饭吃什么")

    restarted = build_engine(root=tmp_path)
    for lane in ("gemini-carbon", "sonnet"):
        assert rows(restarted, character_id="belfast", model_id=lane) == [
            ("user", "晚饭吃什么"),
            ("assistant", f"<bubble>记住了，{lane}。</bubble>"),
        ]
    assert rows(restarted) == []


def test_message_without_a_reply_is_kept_and_retry_does_not_duplicate_it(model, tmp_path):
    model.failing = True
    with pytest.raises(ModelGatewayError):
        build_engine(root=tmp_path).send(**ULRICH, user_text="今天有点累")

    restarted = build_engine(root=tmp_path)
    assert rows(restarted) == [("user", "今天有点累")]

    model.failing = False
    restarted.send(**ULRICH, user_text="今天有点累")
    assert model.prompts[-1].count("今天有点累") == 1
    assert [role for role, _ in rows(restarted)] == ["user", "assistant"]
    assert rows(build_engine(root=tmp_path)) == rows(restarted)


def test_compare_retry_does_not_duplicate_the_unanswered_message(model, tmp_path):
    engine = build_engine(root=tmp_path)
    model.failing = True
    engine.compare(character_id="ulrich", user_text="先做哪件", base_model_id="sonnet")
    model.failing = False
    engine.compare(character_id="ulrich", user_text="先做哪件", base_model_id="sonnet")

    assert [prompt.count("先做哪件") for prompt in model.prompts[-2:]] == [1, 1]
    for lane in ("gemini-carbon", "sonnet"):
        saved = rows(engine, character_id="ulrich", model_id=lane)
        assert [role for role, _ in saved] == ["user", "assistant"]


def test_repeating_an_answered_message_is_a_new_turn(model, tmp_path):
    engine = build_engine(root=tmp_path)
    engine.send(**ULRICH, user_text="在吗")
    engine.send(**ULRICH, user_text="在吗")
    assert [role for role, _ in rows(engine)] == ["user", "assistant"] * 2


def test_demo_replies_are_not_saved_as_real_history(monkeypatch, model, tmp_path):
    monkeypatch.delenv("JUUS_MODEL_BASE_URL")
    demo = build_engine(root=tmp_path)
    demo.send(**ULRICH, user_text="只是看看界面")
    assert len(demo.history(**ULRICH)) == 2

    monkeypatch.setenv("JUUS_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    assert rows(build_engine(root=tmp_path)) == []


def test_unreadable_history_file_stops_startup_and_is_left_untouched(model, tmp_path):
    path = tmp_path / HISTORY_FILE
    path.parent.mkdir()
    path.write_bytes(b"not a database, do not overwrite me " * 40)
    original = path.read_bytes()

    with pytest.raises(SystemExit, match="native-chat.sqlite3"):
        build_engine(root=tmp_path)
    assert path.read_bytes() == original


def test_message_that_cannot_be_saved_is_reported_before_calling_the_model(model, tmp_path):
    engine = build_engine(root=tmp_path)
    path = tmp_path / HISTORY_FILE
    path.unlink()
    path.mkdir()

    with pytest.raises(RuntimeError, match="聊天记录"):
        engine.send(**ULRICH, user_text="这句存不下来")
    assert model.prompts == []
    assert rows(engine) == []
