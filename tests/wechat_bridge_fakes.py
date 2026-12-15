"""In-process fakes for the WeChat bridge tests: agent-wechat HTTP API and a chat model.

FakeWeChat is the harness from the reviewed wechat-alma-bridge fix (N12).
All data is invented.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Server:
    def _serve(self, handler) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class FakeWeChat(_Server):
    def __init__(self, account: str = "acc-test") -> None:
        self.account = account
        self.lock = threading.Lock()
        self.events: list[tuple[int, dict]] = []
        self.messages: dict[str, dict] = {}
        self.fail_get: dict[str, int] = {}
        self.expired: set[str] = set()
        self.sends: list[dict] = []
        self.stream_queries: list[str] = []
        self.hold = 1.0
        self.send_status = 200
        self.send_delay = 0.0
        self._serve(self._make_handler())

    def add_message(self, msg_id: str, body: str, thread: str, event: bool = True) -> None:
        with self.lock:
            self.messages[msg_id] = {
                "id": msg_id, "direction": "incoming", "senderId": thread,
                "body": body, "type": 1, "threadId": thread,
            }
            if event:
                cur = (self.events[-1][0] if self.events else 0) + 1
                self.events.append((cur, {
                    "kind": "message.committed", "cursor": str(cur),
                    "data": {"direction": "incoming", "origin": "live",
                             "threadId": thread, "messageId": msg_id},
                }))

    def sent_texts(self) -> list[str]:
        with self.lock:
            return [s["text"] for s in self.sends]

    def _make_handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                if url.path == "/health":
                    return self._json(200, {"ok": True})
                prefix = f"/v1/accounts/{fake.account}"
                if url.path.startswith(prefix + "/messages/"):
                    mid = urllib.parse.unquote(url.path[len(prefix + "/messages/"):])
                    with fake.lock:
                        if fake.fail_get.get(mid, 0) > 0:
                            fake.fail_get[mid] -= 1
                            return self._json(500, {"error": "boom"})
                        message = fake.messages.get(mid)
                    if not message:
                        return self._json(404, {"error": "nf"})
                    return self._json(200, message)
                if url.path == prefix + "/events/stream":
                    query = urllib.parse.parse_qs(url.query)
                    with fake.lock:
                        fake.stream_queries.append(url.query)
                        if "after" in query:
                            after = int(query["after"][0] or 0)
                            if query["after"][0] in fake.expired:
                                return self._json(410, {"error": "expired"})
                        else:
                            after = fake.events[-1][0] if fake.events else 0
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    end = time.time() + fake.hold
                    try:
                        while time.time() < end:
                            with fake.lock:
                                new = [e for e in fake.events if e[0] > after]
                            for cur, evt in new:
                                self.wfile.write(f"id: {cur}\ndata: {json.dumps(evt)}\n\n".encode())
                                after = cur
                            self.wfile.flush()
                            time.sleep(0.05)
                    except OSError:
                        pass
                    self.close_connection = True
                    return None
                return self._json(404, {"error": "nf"})

            def do_POST(self):
                url = urllib.parse.urlparse(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if url.path == f"/v1/accounts/{fake.account}/sends":
                    with fake.lock:
                        fake.sends.append({**body, "idem": self.headers.get("Idempotency-Key")})
                        sid = len(fake.sends)
                    if fake.send_delay:
                        time.sleep(fake.send_delay)
                    if fake.send_status != 200:
                        return self._json(fake.send_status, {"error": "upstream"})
                    return self._json(200, {"id": f"s{sid}", "state": "queued"})
                return self._json(404, {"error": "nf"})

        return Handler


RECALL_MARK = "指挥官说过：「"


class FakeModel(_Server):
    """OpenAI-compatible ``/chat/completions`` that echoes what it was given.

    Reply: ``REPLY-<last user text>``, plus ``RECALL-<earlier text>`` when the
    prompt carried a recalled memory; proactive prompts get ``PROACTIVE-<type>``.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.fail_next = 0
        # Next N answers are cut off by the provider (finish_reason "length").
        self.cut_next = 0
        self._serve(self._make_handler())

    def calls(self, origin: str | None = None) -> list[dict]:
        with self.lock:
            return [r for r in self.requests
                    if origin is None or r.get("metadata", {}).get("origin") == origin]

    def _answer(self, payload: dict) -> str:
        messages = payload.get("messages", [])
        meta = payload.get("metadata", {})
        if meta.get("origin") == "proactive":
            return f"<bubble>PROACTIVE-{meta.get('trigger_type')}</bubble>"
        last_user = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
        bubbles = [f"<bubble>REPLY-{last_user}</bubble>"]
        recalled = next((m["content"] for m in messages if RECALL_MARK in m.get("content", "")), "")
        if recalled:
            earlier = recalled.split(RECALL_MARK, 1)[1].split("」", 1)[0]
            bubbles.append(f"<bubble>RECALL-{earlier}</bubble>")
        return "".join(bubbles)

    def _make_handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length) or b"{}")
                with fake.lock:
                    fake.requests.append(payload)
                    fail = fake.fail_next > 0
                    if fail:
                        fake.fail_next -= 1
                    cut = not fail and fake.cut_next > 0
                    if cut:
                        fake.cut_next -= 1
                if fail:
                    body = json.dumps({"error": "fake model down"}).encode()
                    self.send_response(503)
                elif cut:
                    body = json.dumps({"choices": [{
                        "message": {"role": "assistant", "content": "<bubble>CUT-半截的</bubble>"},
                        "finish_reason": "length"}]}).encode()
                    self.send_response(200)
                else:
                    content = fake._answer(payload)
                    body = json.dumps(
                        {"choices": [{"message": {"role": "assistant", "content": content}}]}
                    ).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return Handler
