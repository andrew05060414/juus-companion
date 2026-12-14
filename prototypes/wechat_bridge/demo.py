"""Offline demo: fake WeChat + fake model + the real bridge process.

    uv run python -m prototypes.wechat_bridge.demo

Nothing real is contacted: NINEROUTER_* / JUUS_* are removed from the
bridge's environment and both services listen on 127.0.0.1 random ports.
Data goes to a new temp folder, printed at the end.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for _path in (ROOT, ROOT / "server" / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from prototypes.native_chat.history import HistoryStore  # noqa: E402
from prototypes.native_chat.proactive import OutboxStore  # noqa: E402
from tests.wechat_bridge_fakes import FakeModel, FakeWeChat  # noqa: E402

FRIEND = "wxid_demo_friend"
LANE = ("belfast", "gemini-carbon")


def _wait(cond, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.2)
    return False


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="wechat-bridge-demo-"))
    data = work / "data"
    db = data / "native-chat.sqlite3"
    wechat, model = FakeWeChat(), FakeModel()
    history = HistoryStore(db)
    start = datetime.now(timezone.utc) - timedelta(days=3)
    rows = [("user", "我周五有一场虚构的考试"), ("assistant", "<bubble>记下了</bubble>")]
    for i in range(10):
        rows += [("user", f"第{i}条闲聊"), ("assistant", f"<bubble>好的{i}</bubble>")]
    for index, (role, content) in enumerate(rows):
        history.append(LANE, {"id": f"demo-{index}", "role": role, "content": content,
                              "at": (start + timedelta(minutes=index)).isoformat()})
    outbox = OutboxStore(db)
    outbox.set_enabled(LANE[0], True)
    (work / "token.txt").write_text("fake-token", encoding="utf-8")
    config = work / "config.json"
    config.write_text(json.dumps({
        "account_id": "acc-test", "own_username": "wxid_demo_self", "api_url": wechat.url,
        "ssh_tunnel": {"enabled": False}, "token_file": str(work / "token.txt"),
        "allowlist": [FRIEND, "wxid_demo_stranger"], "log_dir": str(work / "logs"),
        "proactive_poll_seconds": 0.5,
        "companion": {"enabled": True, "data_dir": str(data), "proactive_tick_seconds": 0.5,
                      "contacts": {FRIEND: {"character_id": LANE[0], "model_id": LANE[1],
                                            "proactive": True}}},
    }), encoding="utf-8")
    (work / "state.json").write_text(json.dumps({"cursor": "0", "handled_ids": []}), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("NINEROUTER_", "JUUS_"))}
    env.update(JUUS_MODEL_BASE_URL=model.url, JUUS_PROACTIVE_QUIET_HOURS="00:00-00:00",
               PYTHONIOENCODING="utf-8")
    wechat.add_message("demo-m1", "还记得我考试是哪天吗", FRIEND)
    wechat.add_message("demo-m2", "陌生人：在吗", "wxid_demo_stranger")
    wechat.add_message("demo-m3", '带引号"a&echo X>x.txt&rem b" 和 %OS%', FRIEND)
    out = open(work / "bridge-stdout.txt", "ab")
    proc = subprocess.Popen(
        [sys.executable, "-m", "prototypes.wechat_bridge.run", "--config", str(config)],
        cwd=ROOT, env=env, stdout=out, stderr=subprocess.STDOUT)
    ok = True
    try:
        ok &= _wait(lambda: len(wechat.sent_texts()) >= 2)
        ok &= _wait(lambda: json.loads((work / "state.json").read_text(encoding="utf-8"))
                    .get("proactive_cursor") is not None)
        now = datetime.now(timezone.utc)
        outbox.add(request_key="demo-reminder", character_id=LANE[0], model_id=LANE[1],
                   trigger_type="reminder", note="喝水", due_at=now, now=now)
        ok &= _wait(lambda: len(wechat.sent_texts()) >= 3)
        time.sleep(2)  # anything sent twice would show up here
    finally:
        proc.kill()
        proc.wait(10)
        out.close()
        wechat.close()
        model.close()
    print("=== 假微信收到的消息（按顺序） ===")
    for send in wechat.sends:
        print(f"-> {send['threadId']}: {send['text']!r}")
    print(f"=== 模型调用 {len(model.requests)} 次（假模型，127.0.0.1） ===")
    stranger = any(s["threadId"] != FRIEND for s in wechat.sends)
    injected = (work / "x.txt").exists() or (ROOT / "x.txt").exists()
    print(f"陌生人收到回复：{'是（不对）' if stranger else '否'}；命令被执行：{'是（不对）' if injected else '否'}")
    print(f"数据和日志在：{work}")
    good = ok and len(wechat.sends) == 3 and not stranger and not injected
    print("结果：通过" if good else "结果：不通过")
    return 0 if good else 1


if __name__ == "__main__":
    raise SystemExit(main())
