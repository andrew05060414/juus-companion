"""The three fixes N12 made to the original bridge after its round-2 review (commit 6a37f00),
ported to the companion bridge.

1. A message that has failed twice before any reply exists no longer holds up the
   same contact's later messages for an hour.
2. Never send half an answer: a model reply the provider cut off (``finish_reason``
   ``length`` / ``content_filter``) is an error, retried, never sent or saved.
3. If saving the ``sending`` stage fails, nothing was sent yet: retry normally
   instead of recording the reply as "may have been sent".

All data is invented; the only model is a fake on 127.0.0.1.
"""
# ruff: noqa: F811 - the shared fixtures are imported by name, then used as arguments

from __future__ import annotations

import logging
import time

import pytest

from prototypes.shared.model_gateway import ModelGatewayError, OpenAICompatibleGateway
from prototypes.wechat_bridge import bridge as bridge_mod
from tests.test_wechat_bridge import (  # noqa: F401 - fixtures
    FRIEND,
    bridges,
    make,
    model,
    wait_until,
    wechat,
)

# ---- 1. one stuck message does not block the contact ---------------------------------


def _store(tmp_path, pending):
    state = bridge_mod.StateStore(tmp_path / "state.json")
    state.data["pending"] = pending
    return state


def test_stuck_message_does_not_block_contact(tmp_path):
    state = _store(tmp_path, [
        {"id": "a", "thread": "t", "attempts": 3, "next_try": 9e18, "stage": "new"},
        {"id": "b", "thread": "t", "attempts": 0, "next_try": 0, "stage": "new"},
    ])
    assert state.next_due(100)["id"] == "b"


def test_order_kept_while_first_is_fresh_or_has_a_reply_waiting(tmp_path):
    # "ready": the reply exists (saved in the chat) and only the WeChat send failed.
    for head in ({"attempts": 1, "stage": "new"}, {"attempts": 5, "stage": "ready"}):
        state = _store(tmp_path, [
            dict(head, id="a", thread="t", next_try=9e18),
            {"id": "b", "thread": "t", "attempts": 0, "next_try": 0, "stage": "new"},
        ])
        assert state.next_due(100) is None, head


# ---- 2. never send half an answer -----------------------------------------------------


def test_cut_off_model_reply_is_never_sent(tmp_path, wechat, model, bridges):
    model.cut_next = 1
    bridge = make(bridges, tmp_path, wechat, model)
    wechat.add_message("m1", "讲个长故事", FRIEND)
    bridge.start()
    assert wait_until(lambda: wechat.sent_texts(), 20), bridge.logs()[-2000:]
    time.sleep(1)
    assert wechat.sent_texts() == ["REPLY-讲个长故事"]
    assert len(model.calls()) == 2
    assert [(row[3], row[4]) for row in bridge.rows()] == [
        ("user", "讲个长故事"), ("assistant", "<bubble>REPLY-讲个长故事</bubble>")]


def test_gateway_rejects_cut_off_output_only_when_asked(model):
    strict = OpenAICompatibleGateway(model.url, model="m", reject_cut_off=True)
    loose = OpenAICompatibleGateway(model.url, model="m")
    messages = [{"role": "user", "content": "hi"}]
    model.cut_next = 1
    with pytest.raises(ModelGatewayError) as err:
        strict.complete(messages=messages, metadata={})
    assert "CUT-" not in str(err.value)  # the fragment is not echoed into logs
    assert "REPLY-hi" in strict.complete(messages=messages, metadata={})  # no finish_reason: fine
    model.cut_next = 1
    assert "CUT-" in loose.complete(messages=messages, metadata={})  # web page: unchanged


# ---- 3. a failed "sending" save is retried, not "send uncertain" ----------------------


class _WX:
    def __init__(self) -> None:
        self.sent: list[tuple] = []

    def get_message(self, _msg_id):
        return {"direction": "incoming", "senderId": "x", "body": "hi", "type": 1}

    def send_text(self, *args):
        self.sent.append(args)


class _Backend:
    def reply(self, *_args):
        return "full answer"


def test_failed_sending_save_is_retried_not_marked_uncertain(tmp_path, monkeypatch):
    state = _store(tmp_path, [{"id": "m1", "thread": "t", "attempts": 0, "next_try": 0,
                               "stage": "new", "enqueued_at": time.time()}])
    wx = _WX()
    worker = bridge_mod.BridgeWorker({"retry_base_seconds": 0}, state, wx,
                                     logging.getLogger("leftovers"), _Backend())
    real = state.update_pending
    busy = {"left": 1}

    def flaky(msg_id, **fields):
        if fields.get("stage") == "sending" and busy["left"]:
            busy["left"] -= 1
            for item in state.data["pending"]:  # like the real one: memory changes, disk write fails
                item.update(fields)
            raise PermissionError("file busy")
        return real(msg_id, **fields)

    monkeypatch.setattr(state, "update_pending", flaky)
    assert worker.process_due()
    assert wx.sent == []
    assert state.data["pending"][0]["stage"] == "ready"
    assert worker.process_due()  # next attempt sends normally
    assert [args[1] for args in wx.sent] == ["full answer"]
    assert state.data["pending"] == [] and state.data["failed"] == []


# ---- taking over the state file of the bridge running now (N12 version) -------------


def test_state_file_of_the_n12_bridge_can_be_taken_over(tmp_path, wechat, model, bridges):
    """Copying the running N12 bridge's state.json in whole: its cursor is resumed, a message
    it had asked Alma about but not answered is answered here, and one it was in the middle
    of sending is not sent again."""
    now = time.time()
    n12_state = {
        "cursor": "1",
        "threads": {FRIEND: "alma-thread-test"},
        "handled_ids": ["m0"],
        "pending": [
            {"id": "m2", "thread": FRIEND, "attempts": 0, "next_try": 0, "stage": "sending",
             "enqueued_at": now},
            {"id": "m1", "thread": FRIEND, "attempts": 1, "next_try": 0, "stage": "alma_sent",
             "reask": False, "enqueued_at": now},
        ],
        "failed": [],
    }
    wechat.add_message("m2", "旧桥正在发的", FRIEND, event=False)
    wechat.add_message("m1", "旧桥收下没回的", FRIEND, event=False)
    bridge = make(bridges, tmp_path, wechat, model, state=n12_state)
    bridge.start()
    assert wait_until(lambda: wechat.sent_texts(), 20), bridge.logs()[-2000:]
    time.sleep(1)
    assert wechat.sent_texts() == ["REPLY-旧桥收下没回的"]
    assert wait_until(lambda: "m2" in bridge.failed_ids(), 5)
    assert any(q == "after=1" for q in wechat.stream_queries)


# ---- review: a reply that is cut off every time ---------------------------------------


class _AlwaysCutOff:
    """Backend whose model cuts off every answer to message "a"; "b" is answered."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def reply(self, _thread, message_id, _body):
        self.calls.append(message_id)
        if message_id == "a":
            raise ModelGatewayError("model reply was cut off (finish_reason=length)")
        return "answer to b"


def test_always_cut_off_reply_is_asked_a_bounded_number_of_times(tmp_path):
    """No endless re-asking (quota) and no endless blocking: "a" is asked max_attempts
    times then listed as failed; after its 2nd failure the contact's next message goes."""
    now = time.time()
    state = _store(tmp_path, [
        {"id": "a", "thread": "t", "attempts": 0, "next_try": 0, "stage": "new", "enqueued_at": now},
        {"id": "b", "thread": "t", "attempts": 0, "next_try": 0, "stage": "new", "enqueued_at": now},
    ])
    wx, backend = _WX(), _AlwaysCutOff()
    worker = bridge_mod.BridgeWorker({"retry_base_seconds": 1000}, state, wx,
                                     logging.getLogger("leftovers"), backend)
    assert worker.process_due()  # a: 1st failure, retry far in the future
    assert not worker.process_due()  # b still waits behind a (order kept)
    for _ in range(50):
        if worker.process_due():
            continue
        if not state.data["pending"]:
            break
        for item in state.data["pending"]:
            item["next_try"] = 0  # nothing due: let time pass until the next retry
    assert backend.calls.count("a") == worker.max_attempts == 8
    assert backend.calls.index("b") == 2  # answered right after a's 2nd failure
    assert [args[1] for args in wx.sent] == ["answer to b"]
    assert state.data["pending"] == []
    assert [f["id"] for f in state.data["failed"]] == ["a"]
