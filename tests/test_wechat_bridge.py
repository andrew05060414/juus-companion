"""WeChat bridge -> companion -> WeChat, end to end against fake services.

The bridge runs as a real subprocess (so kill/restart is real) with a fake
agent-wechat daemon and a fake OpenAI-compatible model. Every NINEROUTER_* /
JUUS_* variable is removed from its environment; the only model it can reach
is the fake one. All chat data is invented.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from prototypes.native_chat.engine import LocalChatEngine
from prototypes.native_chat.history import HistoryStore
from prototypes.native_chat.models import GatewayRouter, ModelProfile
from prototypes.native_chat.proactive import OutboxStore
from tests.wechat_bridge_fakes import FakeModel, FakeWeChat

ROOT = Path(__file__).resolve().parents[1]
FRIEND = "wxid_friend_test"
STRANGER = "wxid_stranger_test"
LANE = ("belfast", "gemini-carbon")


def wait_until(cond, timeout=10.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()


def reply_key(message_id: str, lane=LANE) -> str:
    return hashlib.sha256(f"{lane[0]}|{lane[1]}|{message_id}".encode()).hexdigest()[:32]


class Bridge:
    def __init__(self, tmp: Path, wechat: FakeWeChat, model: FakeModel | None, *,
                 companion=None, cfg_extra=None, state=None) -> None:
        self.tmp = tmp
        self.wechat = wechat
        self.proc = None
        self.data_dir = tmp / "data"
        (tmp / "token.txt").write_text("fake-token", encoding="utf-8")
        comp = {
            "enabled": True,
            "data_dir": str(self.data_dir),
            "contacts": {FRIEND: {"character_id": LANE[0], "model_id": LANE[1]}},
            "proactive_tick_seconds": 0.3,
        }
        comp.update(companion or {})
        cfg = {
            "account_id": "acc-test",
            "own_username": "wxid_self_test",
            "api_url": wechat.url,
            "ssh_tunnel": {"enabled": False},
            "token_file": str(tmp / "token.txt"),
            "allowlist": [FRIEND, STRANGER],
            "log_dir": str(tmp / "logs"),
            "retry_base_seconds": 0.5,
            "max_attempts": 8,
            "proactive_poll_seconds": 0.3,
            "companion": comp,
        }
        cfg.update(cfg_extra or {})
        self.config = tmp / "config.json"
        self.config.write_text(json.dumps(cfg), encoding="utf-8")
        if state is not False:
            st = {"cursor": "0", "threads": {}, "handled_ids": []}
            st.update(state or {})
            (tmp / "state.json").write_text(json.dumps(st), encoding="utf-8")
        env = {k: v for k, v in os.environ.items()
               if not k.upper().startswith(("NINEROUTER_", "JUUS_"))}
        if model is not None:
            env["JUUS_MODEL_BASE_URL"] = model.url
        env["JUUS_PROACTIVE_QUIET_HOURS"] = "00:00-00:00"  # never quiet, whatever the clock says
        env["PYTHONIOENCODING"] = "utf-8"
        self.env = env

    def start(self):
        self.out = open(self.tmp / "stdout.txt", "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "prototypes.wechat_bridge.run", "--config", str(self.config)],
            cwd=ROOT, env=self.env, stdout=self.out, stderr=subprocess.STDOUT)
        return self

    def stop(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait(10)
            self.out.close()
            self.proc = None

    def logs(self) -> str:
        text = ""
        for path in [self.tmp / "stdout.txt", *sorted((self.tmp / "logs").glob("bridge.log*"))]:
            if path.exists():
                text += path.read_text(encoding="utf-8", errors="replace")
        return text

    def state(self) -> dict:
        return json.loads((self.tmp / "state.json").read_text(encoding="utf-8"))

    def status(self) -> dict:
        path = self.tmp / "bridge_status.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def failed_ids(self) -> list[str]:
        return [f.get("id") for f in self.status().get("failed", [])]

    def rows(self) -> list[tuple]:
        with sqlite3.connect(self.data_dir / "native-chat.sqlite3") as connection:
            return connection.execute(
                "SELECT id, character_id, model_id, role, content FROM messages ORDER BY seq"
            ).fetchall()


@pytest.fixture
def wechat():
    server = FakeWeChat()
    yield server
    server.close()


@pytest.fixture
def model():
    server = FakeModel()
    yield server
    server.close()


@pytest.fixture
def bridges():
    made: list[Bridge] = []
    yield made
    for bridge in made:
        bridge.stop()


def make(bridges, *args, **kwargs) -> Bridge:
    bridge = Bridge(*args, **kwargs)
    bridges.append(bridge)
    return bridge


def seed_history(data_dir: Path, rows: list[tuple[str, str]], lane=LANE) -> None:
    store = HistoryStore(data_dir / "native-chat.sqlite3")
    start = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
    for index, (role, content) in enumerate(rows):
        store.append(lane, {"id": f"seed-{index}", "role": role, "content": content,
                            "at": (start + timedelta(minutes=index)).isoformat()})


def add_ready_job(data_dir: Path, message_id: str, *, trigger="greeting", ready_at=None,
                  content="<bubble>PROACTIVE-seeded</bubble>") -> None:
    """A proactive message already composed (as the web page's scheduler would leave it)."""
    outbox = OutboxStore(data_dir / "native-chat.sqlite3")
    now = ready_at or datetime.now(timezone.utc)
    job = outbox.add(request_key=f"req-{message_id}", character_id=LANE[0], model_id=LANE[1],
                     trigger_type=trigger, note="", due_at=now, now=now)
    with sqlite3.connect(data_dir / "native-chat.sqlite3") as connection:
        connection.execute(
            "UPDATE outbox SET state='ready', message_id=?, content=?, ready_at=? WHERE id=?",
            (message_id, content, now.isoformat(), job["id"]))


# ---- the happy path, with long-term memory ------------------------------------------

def test_wechat_message_gets_companion_reply_with_memory(tmp_path, wechat, model, bridges):
    bridge = make(bridges, tmp_path, wechat, model)
    filler = []
    for i in range(10):
        filler += [("user", f"第{i}条闲聊"), ("assistant", f"<bubble>好的{i}</bubble>")]
    seed_history(bridge.data_dir, [("user", "我周五有一场虚构的考试"),
                                   ("assistant", "<bubble>记下了</bubble>"), *filler])
    wechat.add_message("m1", "还记得我考试是哪天吗", FRIEND)
    bridge.start()
    assert wait_until(lambda: wechat.sent_texts(), 15), bridge.logs()[-2000:]
    time.sleep(1)
    assert wechat.sent_texts() == ["REPLY-还记得我考试是哪天吗\nRECALL-我周五有一场虚构的考试"]
    assert wechat.sends[0]["threadId"] == FRIEND
    assert len(model.calls("single")) == 1
    key = reply_key("m1")
    ids = [row[0] for row in bridge.rows()]
    assert ids[-2:] == [f"wx-u-{key}", f"wx-a-{key}"], "WeChat turn not saved in the companion lane"


def test_off_by_default(tmp_path, wechat, model, bridges):
    bridge = make(bridges, tmp_path, wechat, model, companion={"enabled": False})
    wechat.add_message("m1", "在吗", FRIEND)
    bridge.start()
    assert bridge.proc.wait(15) == 0
    assert wechat.stream_queries == [] and wechat.sent_texts() == [] and model.calls() == []


def test_only_bound_allowlisted_contacts_are_answered(tmp_path, wechat, model, bridges):
    bridge = make(bridges, tmp_path, wechat, model)
    wechat.add_message("s1", "陌生人消息", STRANGER)          # allow-listed but not bound
    wechat.add_message("s2", "外人消息", "wxid_not_listed")  # neither
    wechat.add_message("m1", "朋友消息", FRIEND)
    bridge.start()
    assert wait_until(lambda: wechat.sent_texts(), 15)
    time.sleep(1.5)
    assert wechat.sent_texts() == ["REPLY-朋友消息"]
    assert len(model.calls()) == 1


def test_refuses_to_start_without_a_real_model(tmp_path, wechat, bridges):
    bridge = make(bridges, tmp_path, wechat, None)
    wechat.add_message("m1", "在吗", FRIEND)
    bridge.start()
    assert bridge.proc.wait(15) == 2
    assert wechat.sent_texts() == []
    assert "demo replies" in bridge.logs()


# ---- not lost, not answered twice ---------------------------------------------------

def test_model_failure_is_retried_without_duplicate_turns(tmp_path, wechat, model, bridges):
    model.fail_next = 2
    bridge = make(bridges, tmp_path, wechat, model)
    wechat.add_message("m1", "第一句", FRIEND)
    bridge.start()
    assert wait_until(lambda: wechat.sent_texts(), 20), bridge.logs()[-2000:]
    time.sleep(1)
    assert wechat.sent_texts() == ["REPLY-第一句"]
    assert len(model.calls()) == 3
    roles = [(row[3], row[4]) for row in bridge.rows()]
    assert roles == [("user", "第一句"), ("assistant", "<bubble>REPLY-第一句</bubble>")]
    # the retried prompt does not contain the message twice
    last_prompt = [m["content"] for m in model.calls()[-1]["messages"] if m["role"] == "user"]
    assert last_prompt.count("第一句") == 1


def test_saved_reply_is_sent_without_calling_the_model_again(tmp_path, wechat, model, bridges):
    """Crash after the reply was saved but before the send started: reuse it."""
    bridge = make(bridges, tmp_path, wechat, model, state={
        "cursor": "1",
        "pending": [{"id": "m1", "thread": FRIEND, "attempts": 0, "next_try": 0,
                     "stage": "new", "enqueued_at": time.time()}]})
    wechat.add_message("m1", "早上好", FRIEND)
    key = reply_key("m1")
    store = HistoryStore(bridge.data_dir / "native-chat.sqlite3")
    now = datetime.now(timezone.utc).isoformat()
    store.append(LANE, {"id": f"wx-u-{key}", "role": "user", "content": "早上好", "at": now})
    store.append(LANE, {"id": f"wx-a-{key}", "role": "assistant",
                        "content": "<bubble>早。</bubble><bubble>今天也加油。</bubble>", "at": now})
    bridge.start()
    assert wait_until(lambda: wechat.sent_texts(), 15)
    time.sleep(1)
    assert wechat.sent_texts() == ["早。\n今天也加油。"]
    assert model.calls() == []
    assert len(bridge.rows()) == 2


def test_fetch_failure_is_retried(tmp_path, wechat, model, bridges):
    wechat.add_message("m1", "取消息会先失败", FRIEND)
    wechat.fail_get["m1"] = 1
    make(bridges, tmp_path, wechat, model).start()
    assert wait_until(lambda: wechat.sent_texts() == ["REPLY-取消息会先失败"], 15)


def test_http_5xx_on_send_is_not_resent(tmp_path, wechat, model, bridges):
    wechat.send_status = 502
    wechat.add_message("m1", "五百", FRIEND)
    bridge = make(bridges, tmp_path, wechat, model).start()
    assert wait_until(lambda: wechat.sent_texts(), 15)
    time.sleep(4)
    assert len(wechat.sent_texts()) == 1
    assert wait_until(lambda: "m1" in bridge.failed_ids(), 5)


def test_send_interrupted_by_restart_is_not_resent(tmp_path, wechat, model, bridges):
    wechat.send_delay = 5
    wechat.add_message("m1", "被打断", FRIEND)
    bridge = make(bridges, tmp_path, wechat, model).start()
    assert wait_until(lambda: wechat.sent_texts(), 15)
    bridge.stop()  # killed while waiting for the send response
    wechat.send_delay = 0
    bridge.start()
    time.sleep(4)
    assert len(wechat.sent_texts()) == 1, "sent again after restart"
    assert wait_until(lambda: "m1" in bridge.failed_ids(), 5)
    assert len(model.calls()) == 1


def test_same_contact_in_order(tmp_path, wechat, model, bridges):
    model.fail_next = 1  # the first message needs a retry; the second must still wait for it
    wechat.add_message("m1", "先", FRIEND)
    wechat.add_message("m2", "后", FRIEND)
    make(bridges, tmp_path, wechat, model).start()
    assert wait_until(lambda: len(wechat.sent_texts()) >= 2, 20)
    assert wechat.sent_texts() == ["REPLY-先", "REPLY-后"]


# ---- proactive messages use the same send path ---------------------------------------

def _enable_proactive(data_dir: Path) -> None:
    HistoryStore(data_dir / "native-chat.sqlite3")  # creates the folder and the messages table
    OutboxStore(data_dir / "native-chat.sqlite3").set_enabled(LANE[0], True)


PROACTIVE_ON = {"contacts": {FRIEND: {"character_id": LANE[0], "model_id": LANE[1],
                                      "proactive": True}}}


def test_proactive_reminder_goes_out_through_the_bridge(tmp_path, wechat, model, bridges):
    bridge = make(bridges, tmp_path, wechat, model, companion=PROACTIVE_ON)
    _enable_proactive(bridge.data_dir)
    bridge.start()
    assert wait_until(lambda: (tmp_path / "state.json").exists()
                      and bridge.state().get("proactive_cursor"), 15)
    # what the web page's "秒后来找我" stores: a scheduled reminder, due now
    outbox = OutboxStore(bridge.data_dir / "native-chat.sqlite3")
    now = datetime.now(timezone.utc)
    outbox.add(request_key="req-1", character_id=LANE[0], model_id=LANE[1],
               trigger_type="reminder", note="喝水", due_at=now, now=now)
    assert wait_until(lambda: wechat.sent_texts(), 15), bridge.logs()[-2000:]
    time.sleep(2)
    assert wechat.sent_texts() == ["PROACTIVE-reminder"]
    assert wechat.sends[0]["idem"].startswith("juus-proactive-p-")
    assert len(model.calls("proactive")) == 1
    proactive_rows = [row for row in bridge.rows() if row[0].startswith("p-")]
    assert len(proactive_rows) == 1, "proactive message not in the companion's history"


def test_proactive_composed_before_hookup_is_not_sent(tmp_path, wechat, model, bridges):
    bridge = make(bridges, tmp_path, wechat, model, companion=PROACTIVE_ON)
    _enable_proactive(bridge.data_dir)
    add_ready_job(bridge.data_dir, "p-old")
    bridge.start()
    assert wait_until(lambda: (tmp_path / "state.json").exists()
                      and bridge.state().get("proactive_cursor"), 15)
    time.sleep(2)
    assert wechat.sent_texts() == []


def test_proactive_off_for_contact_by_default(tmp_path, wechat, model, bridges):
    bridge = make(bridges, tmp_path, wechat, model)  # binding without "proactive"
    _enable_proactive(bridge.data_dir)
    bridge.start()
    assert wait_until(lambda: bridge.status().get("connected"), 15)
    time.sleep(1)
    add_ready_job(bridge.data_dir, "p-new")
    time.sleep(2.5)
    assert wechat.sent_texts() == []


def test_proactive_send_interrupted_is_not_resent(tmp_path, wechat, model, bridges):
    bridge = make(bridges, tmp_path, wechat, model, companion=PROACTIVE_ON)
    _enable_proactive(bridge.data_dir)
    wechat.send_delay = 5
    bridge.start()
    assert wait_until(lambda: (tmp_path / "state.json").exists()
                      and bridge.state().get("proactive_cursor"), 15)
    add_ready_job(bridge.data_dir, "p-new")
    assert wait_until(lambda: wechat.sent_texts(), 15)
    bridge.stop()
    wechat.send_delay = 0
    bridge.start()
    time.sleep(4)
    assert wechat.sent_texts() == ["PROACTIVE-seeded"]
    assert wait_until(lambda: "proactive:p-new" in bridge.failed_ids(), 5)


def test_stale_proactive_greeting_is_not_sent(tmp_path, wechat, model, bridges):
    since = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    bridge = make(bridges, tmp_path, wechat, model, companion=PROACTIVE_ON,
                  state={"proactive_cursor": {"hooked_at": since, "watermark": since}})
    _enable_proactive(bridge.data_dir)
    add_ready_job(bridge.data_dir, "p-late", ready_at=datetime.now(timezone.utc) - timedelta(hours=2))
    bridge.start()
    assert wait_until(lambda: "proactive:p-late" in bridge.failed_ids(), 15)
    assert wechat.sent_texts() == []


# ---- no command execution, no text in logs -------------------------------------------

def test_message_text_reaches_model_verbatim_and_never_a_shell(tmp_path, wechat, model, bridges):
    body = 'MSGinj 他说"a&echo INJECTED>injected.txt&rem b"好 50% & | > %OS%'
    wechat.add_message("m1", body, FRIEND)
    bridge = make(bridges, tmp_path, wechat, model).start()
    assert wait_until(lambda: wechat.sent_texts(), 15)
    # long text is split into bubbles (one per line) by the chat formatter
    assert [text.replace("\n", "") for text in wechat.sent_texts()] == [f"REPLY-{body}"]
    user_texts = [m["content"] for m in model.calls()[0]["messages"] if m["role"] == "user"]
    assert user_texts[-1] == body
    assert not (tmp_path / "injected.txt").exists() and not (ROOT / "injected.txt").exists()
    assert "MSGinj" not in bridge.logs()
    assert "MSGinj" not in (tmp_path / "state.json").read_text(encoding="utf-8")
    assert "MSGinj" not in (tmp_path / "bridge_status.json").read_text(encoding="utf-8")


def test_bridge_code_runs_no_subprocess_except_the_ssh_tunnel():
    """The N12 command-injection fix: message text must never reach a command line."""
    for name in ("bridge.py", "companion.py", "run.py"):
        tree = ast.parse((ROOT / "prototypes" / "wechat_bridge" / name).read_text(encoding="utf-8"))
        calls = [
            f"{node.func.value.id}.{node.func.attr}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in {"subprocess", "os"}
        ]
        expected = ["subprocess.Popen"] if name == "bridge.py" else []
        assert calls == expected, f"{name}: {calls}"


# ---- engine: fixed row IDs ------------------------------------------------------------

class _CountingGateway:
    def __init__(self, fail=0):
        self.calls = 0
        self.fail = fail

    def complete(self, *, messages, metadata):
        self.calls += 1
        if self.fail:
            self.fail -= 1
            raise RuntimeError("down")
        return "<bubble>好</bubble>"


def _engine(tmp_path, gateway):
    profile = ModelProfile(id="m", label="M", model_name="m", base_url="http://127.0.0.1:9",
                           api_key_env="X")
    store = HistoryStore(tmp_path / "h.sqlite3")
    return LocalChatEngine(router=GatewayRouter({"m": gateway}, [profile]), store=store), store


def test_fixed_ids_reuse_saved_reply_and_retry_once(tmp_path):
    gateway = _CountingGateway(fail=1)
    engine, store = _engine(tmp_path, gateway)
    with pytest.raises(RuntimeError):
        engine.send(character_id="belfast", model_id="m", user_text="嗨",
                    user_row_id="wx-u-1", reply_row_id="wx-a-1")
    engine.send(character_id="belfast", model_id="m", user_text="嗨",
                user_row_id="wx-u-1", reply_row_id="wx-a-1")
    engine.send(character_id="belfast", model_id="m", user_text="嗨",
                user_row_id="wx-u-1", reply_row_id="wx-a-1")
    assert gateway.calls == 2
    rows = store.load()[("belfast", "m")]
    assert [row["id"] for row in rows] == ["wx-u-1", "wx-a-1"]
    # a fresh engine (restart) sees the saved reply too
    fresh, _ = _engine(tmp_path, gateway)
    reply = fresh.send(character_id="belfast", model_id="m", user_text="嗨",
                       user_row_id="wx-u-1", reply_row_id="wx-a-1")
    assert [b.text for b in reply.bubbles] == ["好"] and gateway.calls == 2


def test_refresh_picks_up_rows_written_elsewhere(tmp_path):
    engine, store = _engine(tmp_path, _CountingGateway())
    store.append(("belfast", "m"), {"id": "web-1", "role": "user", "content": "网页上说的",
                                    "at": datetime.now(timezone.utc).isoformat()})
    assert engine.history("belfast", "m") == []
    engine.refresh()
    assert [row["id"] for row in engine.history("belfast", "m")] == ["web-1"]
