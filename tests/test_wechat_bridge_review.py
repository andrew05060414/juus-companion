"""Second-reviewer checks for the WeChat bridge (night-shift N15 review).

Same fakes and harness as ``test_wechat_bridge.py``: a fake agent-wechat, a
fake OpenAI-compatible model, the real bridge as a subprocess, NINEROUTER_* /
JUUS_* removed from its environment. All data is invented.
"""
# ruff: noqa: F811 - the shared fixtures are imported by name, then used as arguments

from __future__ import annotations

import sqlite3
import threading
import time

from prototypes.native_chat.engine import LocalChatEngine
from prototypes.native_chat.history import HistoryStore
from prototypes.native_chat.models import GatewayRouter, ModelProfile
from tests.test_wechat_bridge import (  # noqa: F401 - fixtures
    FRIEND,
    LANE,
    PROACTIVE_ON,
    STRANGER,
    _enable_proactive,
    add_ready_job,
    bridges,
    make,
    model,
    wait_until,
    wechat,
)


def test_proactive_never_goes_to_a_contact_outside_the_allowlist(tmp_path, wechat, model, bridges):
    """Bound with proactive on, but not allow-listed: nothing may be sent to it."""
    contacts = {FRIEND: {"character_id": LANE[0], "model_id": LANE[1], "proactive": True},
                STRANGER: {"character_id": "enterprise", "model_id": LANE[1]}}
    bridge = make(bridges, tmp_path, wechat, model, companion={"contacts": contacts},
                  cfg_extra={"allowlist": [STRANGER]})
    _enable_proactive(bridge.data_dir)
    bridge.start()
    assert wait_until(lambda: (tmp_path / "state.json").exists()
                      and bridge.state().get("proactive_cursor"), 15), bridge.logs()[-2000:]
    add_ready_job(bridge.data_dir, "p-new")
    time.sleep(3)
    assert wechat.sent_texts() == []


def test_proactive_failure_does_not_block_replies(tmp_path, wechat, model, bridges):
    """A broken proactive side (here: unreadable cursor) must not stop answering messages."""
    bridge = make(bridges, tmp_path, wechat, model, companion=PROACTIVE_ON,
                  state={"proactive_cursor": {"hooked_at": "not-a-time"}})
    _enable_proactive(bridge.data_dir)
    wechat.add_message("m1", "在吗", FRIEND)
    bridge.start()
    assert wait_until(lambda: wechat.sent_texts() == ["REPLY-在吗"], 15), bridge.logs()[-2000:]


def test_enabled_must_be_true_not_just_truthy(tmp_path, wechat, model, bridges):
    bridge = make(bridges, tmp_path, wechat, model, companion={"enabled": "false"})
    wechat.add_message("m1", "在吗", FRIEND)
    bridge.start()
    assert bridge.proc.wait(15) == 0
    assert wechat.stream_queries == [] and wechat.sent_texts() == []


def test_proactive_must_be_true_not_just_truthy(tmp_path, wechat, model, bridges):
    bridge = make(bridges, tmp_path, wechat, model, companion={"contacts": {
        FRIEND: {"character_id": LANE[0], "model_id": LANE[1], "proactive": "false"}}})
    _enable_proactive(bridge.data_dir)
    bridge.start()
    assert wait_until(lambda: bridge.status().get("connected"), 15)
    time.sleep(1)
    add_ready_job(bridge.data_dir, "p-new")
    time.sleep(2.5)
    assert wechat.sent_texts() == []


def test_second_bridge_on_same_state_refuses_to_start(tmp_path, wechat, model, bridges):
    """Two copies on one state file would answer every message twice."""
    first = make(bridges, tmp_path, wechat, model).start()
    assert wait_until(lambda: first.status().get("connected"), 15), first.logs()[-2000:]
    second = make(bridges, tmp_path, wechat, model, state=False)  # keep the first one's state
    second.start()
    assert second.proc.wait(15) == 3
    assert "already running" in second.logs()
    wechat.add_message("m1", "只回一次", FRIEND)
    assert wait_until(lambda: wechat.sent_texts(), 15)
    time.sleep(2)
    assert wechat.sent_texts() == ["REPLY-只回一次"]


def test_locked_database_is_retried_and_answered_once(tmp_path, wechat, model, bridges):
    """The web page holding a write lock longer than SQLite's 5 s wait: retry, one reply."""
    bridge = make(bridges, tmp_path, wechat, model)
    bridge.start()
    assert wait_until(lambda: bridge.status().get("connected"), 15), bridge.logs()[-2000:]
    locker = sqlite3.connect(bridge.data_dir / "native-chat.sqlite3", isolation_level=None,
                             check_same_thread=False)
    locker.execute("BEGIN EXCLUSIVE")
    released = threading.Event()

    def release_later():
        time.sleep(7)
        locker.execute("COMMIT")
        locker.close()
        released.set()

    threading.Thread(target=release_later, daemon=True).start()
    wechat.add_message("m1", "锁住时发来", FRIEND)
    assert wait_until(lambda: wechat.sent_texts(), 30), bridge.logs()[-2000:]
    time.sleep(2)
    assert released.is_set()
    assert wechat.sent_texts() == ["REPLY-锁住时发来"]
    assert "锁住时发来" not in bridge.logs()


class _Gateway:
    def __init__(self):
        self.calls = 0

    def complete(self, *, messages, metadata):
        self.calls += 1
        return f"<bubble>答{self.calls}</bubble>"


def test_web_rows_written_between_retries_do_not_change_the_saved_reply(tmp_path):
    """Bridge and web page share one file: the bridge reuses its own saved reply."""
    profile = ModelProfile(id="m", label="M", model_name="m", base_url="http://127.0.0.1:9",
                           api_key_env="X")
    path = tmp_path / "h.sqlite3"
    gateway = _Gateway()
    bridge_engine = LocalChatEngine(router=GatewayRouter({"m": gateway}, [profile]),
                                    store=HistoryStore(path))
    web_engine = LocalChatEngine(router=GatewayRouter({"m": gateway}, [profile]),
                                 store=HistoryStore(path))
    first = bridge_engine.send(character_id="belfast", model_id="m", user_text="微信",
                               user_row_id="wx-u-1", reply_row_id="wx-a-1")
    web_engine.send(character_id="belfast", model_id="m", user_text="网页")
    bridge_engine.refresh()
    again = bridge_engine.send(character_id="belfast", model_id="m", user_text="微信",
                               user_row_id="wx-u-1", reply_row_id="wx-a-1")
    assert [b.text for b in again.bubbles] == [b.text for b in first.bubbles] == ["答1"]
    assert gateway.calls == 2
    ids = [row["id"] for row in HistoryStore(path).load()[("belfast", "m")]]
    assert ids.count("wx-a-1") == 1 and ids.count("wx-u-1") == 1
