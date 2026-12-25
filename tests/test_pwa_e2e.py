from __future__ import annotations

import importlib
import json
import shutil
import socket
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import unquote, urlparse

import pytest

from juus_server.pwa_host import (
    PwaStaticServer,
    default_pwa_root,
    resolve_local_avatar,
    resolve_pwa_asset,
)
from tools.check_repository_guard import scan_paths, tracked_paths

REPO_ROOT = Path(__file__).resolve().parents[1]


class _SqliteStage1HarnessServer(HTTPServer):
    """Minimal real SQLite + SSE server matching the Stage 1 API contract for PWA E2E."""

    def __init__(self, db_path: Path, avatars_dir: Path) -> None:
        self.db_path = db_path
        self.pwa_root = default_pwa_root()
        self.avatars_dir = avatars_dir
        self._init_db()
        super().__init__(("127.0.0.1", 0), _SqliteStage1Handler)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    member_ids TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    sender_name TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    read_at TEXT,
                    reply_to_message_id TEXT
                );
                CREATE TABLE IF NOT EXISTS secretary_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    character_id TEXT NOT NULL
                );
                INSERT OR IGNORE INTO secretary_state(id, character_id) VALUES (1, 'belfast');
                INSERT OR IGNORE INTO conversations(id, type, title, member_ids)
                VALUES
                    ('dm:belfast', 'direct', '贝尔法斯特', '["belfast"]'),
                    ('dm:enterprise', 'direct', '企业', '["enterprise"]'),
                    ('dm:ulrich', 'direct', '乌尔里希·冯·胡滕', '["ulrich"]'),
                    ('dm:kearsarge', 'direct', '奇尔沙治', '["kearsarge"]'),
                    ('dm:moskva', 'direct', '莫斯科', '["moskva"]');
                """
            )


class _SqliteStage1Handler(BaseHTTPRequestHandler):
    server: _SqliteStage1HarnessServer

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/v1/bootstrap":
            with self.server._connect() as conn:
                sec = conn.execute("SELECT character_id FROM secretary_state WHERE id=1").fetchone()
                rows = conn.execute(
                    "SELECT id, type, title, member_ids FROM conversations"
                ).fetchall()
            conversations = [
                {
                    "id": row["id"],
                    "kind": row["type"],
                    "title": row["title"],
                    "character_ids": json.loads(row["member_ids"]),
                }
                for row in rows
            ]
            self._send_json(
                {
                    "secretary": {"character_id": sec["character_id"]},
                    "conversations": conversations,
                }
            )
            return

        if parsed.path.startswith("/api/v1/conversations/") and parsed.path.endswith("/messages"):
            conv_id = unquote(parsed.path.split("/")[4])
            with self.server._connect() as conn:
                rows = conn.execute(
                    "SELECT id, conversation_id, role, sender_id, sender_name, content, "
                    "created_at, read_at, reply_to_message_id "
                    "FROM messages WHERE conversation_id = ? ORDER BY rowid ASC",
                    (conv_id,),
                ).fetchall()
            self._send_json({"items": [dict(row) for row in rows], "next_cursor": None})
            return

        if parsed.path.startswith("/avatars/"):
            resolved = resolve_local_avatar(
                self.server.avatars_dir, parsed.path.removeprefix("/avatars/")
            )
            if resolved is None:
                self.send_error(404)
                return
            body = resolved[0].read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", resolved[1])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        asset = resolve_pwa_asset(self.server.pwa_root, parsed.path)
        if asset is None:
            self.send_error(404)
            return
        body = asset[0].read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", asset[1])
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")

        if parsed.path == "/api/v1/conversations":
            member_ids = payload["character_ids"]
            conv_id = f"group:{'-'.join(member_ids)}"
            with self.server._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO conversations(id, type, title, member_ids) VALUES (?, 'group', ?, ?)",
                    (conv_id, payload["title"], json.dumps(member_ids)),
                )
            self._send_json(
                {
                    "id": conv_id,
                    "kind": "group",
                    "title": payload["title"],
                    "character_ids": member_ids,
                },
                status=201,
            )
            return

        if parsed.path.startswith("/api/v1/conversations/") and parsed.path.endswith("/messages"):
            conv_id = unquote(parsed.path.split("/")[4])
            with self.server._connect() as conn:
                row = conn.execute(
                    "SELECT type, member_ids FROM conversations WHERE id = ?", (conv_id,)
                ).fetchone()
                members = json.loads(row["member_ids"])
                user_id = f"u-{payload.get('client_message_id', '1')}"
                reply_to_message_id = payload.get("reply_to_message_id") or payload.get(
                    "reply_to_id"
                )
                conn.execute(
                    "INSERT INTO messages VALUES (?, ?, 'user', 'user', '指挥官', ?, "
                    "'2026-12-18T12:00:00Z', '2026-12-18T12:00:01Z', ?)",
                    (user_id, conv_id, payload["content"], reply_to_message_id),
                )
                speaker = members[0]
                bubbles = [
                    {
                        "id": f"a-{user_id}-0",
                        "conversation_id": conv_id,
                        "role": "assistant",
                        "sender_id": speaker,
                        "sender_name": speaker,
                        "content": "收到，先歇一会儿。",
                        "created_at": "2026-12-18T12:00:02Z",
                        "delay_ms": 20,
                    },
                    {
                        "id": f"a-{user_id}-1",
                        "conversation_id": conv_id,
                        "role": "assistant",
                        "sender_id": speaker,
                        "sender_name": speaker,
                        "content": "剩下的我替你盯着。",
                        "created_at": "2026-12-18T12:00:03Z",
                        "delay_ms": 25,
                    },
                ]
                for bubble in bubbles:
                    conn.execute(
                        "INSERT INTO messages VALUES (?, ?, 'assistant', ?, ?, ?, ?, NULL, NULL)",
                        (
                            bubble["id"],
                            conv_id,
                            bubble["sender_id"],
                            bubble["sender_name"],
                            bubble["content"],
                            bubble["created_at"],
                        ),
                    )

            sse_body = (
                f"event: read\ndata: {json.dumps({'message_ids': [user_id]})}\n\n"
                f"event: typing\ndata: {json.dumps({'character_id': speaker, 'is_typing': True})}\n\n"
                f"event: bubble\ndata: {json.dumps({'character_id': speaker, 'typing_delay_ms': 20, 'message': bubbles[0]}, ensure_ascii=False)}\n\n"
                f"event: bubble\ndata: {json.dumps({'character_id': speaker, 'typing_delay_ms': 25, 'message': bubbles[1]}, ensure_ascii=False)}\n\n"
                f"event: turn_done\ndata: {json.dumps({'status': 'completed', 'message_count': 2}, ensure_ascii=False)}\n\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Content-Length", str(len(sse_body)))
            self.end_headers()
            self.wfile.write(sse_body)
            return

        if parsed.path.endswith("/read"):
            self._send_json({"ok": True})
            return

        self.send_error(404)

    def _send_json(self, payload: dict, *, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


def test_pwa_static_host_and_avatar_security_boundaries(tmp_path: Path) -> None:
    avatars_dir = tmp_path / "avatars"
    avatars_dir.mkdir()
    # Write a tiny synthetic 1x1-style placeholder byte header only in pytest tmp_path.
    (avatars_dir / "belfast.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    assert resolve_pwa_asset(default_pwa_root(), "../README.md") is None
    assert resolve_local_avatar(avatars_dir, "../secret") is None
    assert resolve_local_avatar(avatars_dir, "missing_ship") is None
    resolved = resolve_local_avatar(avatars_dir, "belfast")
    assert resolved is not None and resolved[1] == "image/png"

    server = PwaStaticServer(("127.0.0.1", 0), avatars_dir=avatars_dir)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert "啾信" in html
            assert "manifest.json" in html
        with urllib.request.urlopen(f"{base}/manifest.json", timeout=5) as resp:
            manifest = json.loads(resp.read().decode("utf-8"))
            assert manifest["display"] == "standalone"
        with urllib.request.urlopen(f"{base}/avatars/belfast", timeout=5) as resp:
            assert resp.headers.get("Content-Type") == "image/png"
        with pytest.raises(urllib.error.HTTPError) as missing_err:
            urllib.request.urlopen(f"{base}/avatars/enterprise", timeout=5)
        assert missing_err.value.code == 404
        missing_err.value.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_pwa_frontend_node_regression_suite() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None, "node is required to run PWA frontend regression tests"
    result = subprocess.run(
        [node_bin, str(REPO_ROOT / "tests" / "test_pwa_ui.mjs")],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"PWA JS regression failed:\n{result.stdout}\n{result.stderr}"
    assert "Summary: 9/9 passed" in result.stdout


def test_pwa_e2e_against_real_sqlite_sse_http_server_and_reload(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None
    db_path = tmp_path / "juus_e2e.sqlite3"
    avatars_dir = tmp_path / "avatars"
    avatars_dir.mkdir()

    server = _SqliteStage1HarnessServer(db_path, avatars_dir)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        api_module_url = (REPO_ROOT / "pwa" / "src" / "api.js").resolve().as_uri()
        state_module_url = (REPO_ROOT / "pwa" / "src" / "state.js").resolve().as_uri()
        ui_module_url = (REPO_ROOT / "pwa" / "src" / "ui.js").resolve().as_uri()
        chars_module_url = (REPO_ROOT / "pwa" / "src" / "characters.js").resolve().as_uri()
        script = f"""
import assert from 'node:assert/strict';
import {{ createJuusApiClient }} from {json.dumps(api_module_url)};
import {{ DEFAULT_CHARACTERS, normalizeCharacter }} from {json.dumps(chars_module_url)};
import {{ normalizeMessage }} from {json.dumps(state_module_url)};
import {{ resolveReplyQuote }} from {json.dumps(ui_module_url)};

const api = createJuusApiClient({{ baseUrl: {json.dumps(base_url)} }});
const boot = await api.fetchBootstrap();
assert.equal(boot.secretary_character_id, 'belfast');
assert.equal(boot.conversations.length, 5);

// 1. Direct chat SSE stream
const directEvents = [];
await api.sendMessageStream(
  {{ id: 'dm:belfast', type: 'direct', character_id: 'belfast' }},
  {{ content: '今晚茶点准备好了吗', client_message_id: 'e2e-direct-1', character_id: 'belfast' }},
  {{ onEvent: (evt) => directEvents.push(evt) }}
);
assert.deepEqual(directEvents.map((e) => e.event), ['read', 'typing', 'bubble', 'bubble', 'turn_done']);

// 1b. Quote-reply to the persisted assistant bubble and verify resolution after reload
const quotedTarget = directEvents.find((e) => e.event === 'bubble').data.message;
await api.sendMessageStream(
  {{ id: 'dm:belfast', type: 'direct', character_id: 'belfast' }},
  {{
    content: '那就麻烦你了',
    client_message_id: 'e2e-quote-1',
    character_id: 'belfast',
    reply_to_message_id: quotedTarget.id,
  }},
  {{ onEvent: () => {{}} }}
);

// 2. Create group + send group SSE message
const group = await api.createGroup({{ title: '港区夜茶', character_ids: ['belfast', 'ulrich'] }});
const groupEvents = [];
await api.sendMessageStream(
  group,
  {{ content: '@乌尔里希·冯·胡滕 今晚放什么唱片', client_message_id: 'e2e-group-1' }},
  {{ onEvent: (evt) => groupEvents.push(evt) }}
);
assert.equal(groupEvents.filter((e) => e.event === 'bubble').length, 2);

// 3. Simulate reload: fetch persisted history from SQLite and resolve quote from reply_to_message_id
const directHistory = (await api.fetchMessages('dm:belfast')).map((m) =>
  normalizeMessage(m, 'dm:belfast')
);
const groupHistory = await api.fetchMessages(group.id);
assert.equal(directHistory.length, 6);
assert.equal(groupHistory.length, 3);
const messagesById = new Map(directHistory.map((m) => [m.id, m]));
const charsById = new Map(DEFAULT_CHARACTERS.map((c) => [c.id, normalizeCharacter(c)]));
const quotedMsg = directHistory.find((m) => m.reply_to_id === quotedTarget.id);
assert.ok(quotedMsg, 'reloaded history keeps reply_to_id');
const resolved = resolveReplyQuote(quotedMsg, messagesById, charsById, {{ title: '贝尔法斯特' }});
assert.equal(resolved.text, quotedTarget.content);
console.log('E2E_OK');
"""
        run_path = tmp_path / "run_e2e.mjs"
        run_path.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [node_bin, str(run_path)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"E2E script failed:\n{result.stdout}\n{result.stderr}"
        assert "E2E_OK" in result.stdout
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _FakeRealStage1Gateway:
    """Deterministic fake gateway for testing real juus_server.app.create_app E2E."""

    async def complete(
        self,
        *,
        messages: Sequence[Mapping[str, str]],
        metadata: Mapping[str, str] | None = None,
        max_tokens: int | None = None,
        model: str | None = None,
    ) -> str:
        del messages, max_tokens, model
        speaker = (metadata or {}).get("speaker_id", "belfast")
        if speaker == "belfast":
            return "<bubble>贝尔法斯特收到，指挥官。</bubble><bubble>红茶这就端来。</bubble>"
        return "<bubble>收到消息了。</bubble>"

    async def aclose(self) -> None:
        return None


def test_pwa_e2e_against_real_stage1_create_app_with_cors_and_quote_reload(
    tmp_path: Path,
) -> None:
    try:
        app_module = importlib.import_module("juus_server.app")
        config_module = importlib.import_module("juus_server.config")
        uvicorn = importlib.import_module("uvicorn")
    except ImportError:
        pytest.skip("requires Stage 1 server (PR #59) juus_server.app.create_app and uvicorn")

    create_app = getattr(app_module, "create_app", None)
    settings_cls = getattr(config_module, "Settings", None)
    if create_app is None or settings_cls is None:
        pytest.skip("requires Stage 1 server (PR #59) create_app and Settings")

    node_bin = shutil.which("node")
    assert node_bin is not None

    avatars_dir = tmp_path / "avatars"
    avatars_dir.mkdir()
    pwa_server = PwaStaticServer(("127.0.0.1", 0), avatars_dir=avatars_dir)
    pwa_thread = Thread(target=pwa_server.serve_forever, daemon=True)
    pwa_thread.start()
    pwa_origin = f"http://127.0.0.1:{pwa_server.server_port}"

    api_port = _find_free_port()
    api_origin = f"http://127.0.0.1:{api_port}"
    settings = settings_cls(
        environment="test",
        model_base_url="https://gateway.invalid/v1",
        model_api_key="test-only-not-a-secret",
        model_name="fictional-model",
        database_url=f"sqlite:///{(tmp_path / 'real_stage1.sqlite3').as_posix()}",
        avatars_dir=avatars_dir.as_posix(),
        debounce_ms=0,
        typing_ms_per_char=0.0,
        cors_origins=(pwa_origin,),
    )
    app = create_app(settings=settings, gateway=_FakeRealStage1Gateway())
    uv_config = uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="error")
    uv_server = uvicorn.Server(uv_config)
    uv_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    api_thread = Thread(target=uv_server.run, daemon=True)
    api_thread.start()

    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{api_origin}/api/v1/health", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.05)
        else:
            pytest.fail("real Stage 1 create_app server did not become healthy in time")

        api_module_url = (REPO_ROOT / "pwa" / "src" / "api.js").resolve().as_uri()
        state_module_url = (REPO_ROOT / "pwa" / "src" / "state.js").resolve().as_uri()
        ui_module_url = (REPO_ROOT / "pwa" / "src" / "ui.js").resolve().as_uri()
        chars_module_url = (REPO_ROOT / "pwa" / "src" / "characters.js").resolve().as_uri()
        script = f"""
import assert from 'node:assert/strict';
import {{ createJuusApiClient }} from {json.dumps(api_module_url)};
import {{ normalizeCharacter }} from {json.dumps(chars_module_url)};
import {{ normalizeMessage }} from {json.dumps(state_module_url)};
import {{ resolveReplyQuote }} from {json.dumps(ui_module_url)};

const pwaOrigin = {json.dumps(pwa_origin)};
const apiOrigin = {json.dumps(api_origin)};

// 1. Static-only PWA host without backend API must fail bootstrap (offline, never connected).
const staticClient = createJuusApiClient({{ baseUrl: pwaOrigin }});
await assert.rejects(() => staticClient.fetchBootstrap(), (err) => err && err.status === 404);

// 2. Verify CORS preflight and cross-origin bootstrap against real PR #59 create_app.
const preflight = await fetch(`${{apiOrigin}}/api/v1/conversations/dm%3Abelfast/messages?stream=true`, {{
  method: 'OPTIONS',
  headers: {{
    Origin: pwaOrigin,
    'Access-Control-Request-Method': 'POST',
    'Access-Control-Request-Headers': 'content-type',
  }},
}});
assert.equal(preflight.status, 200);
assert.equal(preflight.headers.get('access-control-allow-origin'), pwaOrigin);

const corsFetch = (url, options = {{}}) =>
  fetch(url, {{
    ...options,
    headers: {{
      ...(options.headers || {{}}),
      Origin: pwaOrigin,
    }},
  }});

const client = createJuusApiClient({{ baseUrl: apiOrigin, fetchImpl: corsFetch }});
const boot = await client.fetchBootstrap();
assert.equal(boot.characters.length, 5);
assert.equal(boot.secretary_character_id, 'belfast');
const charsById = new Map(boot.characters.map((c) => [c.id, normalizeCharacter(c)]));

// 3. Send direct message via SSE, then quote-reply to the persisted assistant bubble.
const firstEvents = [];
await client.sendMessageStream(
  {{ id: 'dm:belfast', type: 'direct', character_id: 'belfast' }},
  {{ content: '贝尔法斯特，在吗', character_id: 'belfast' }},
  {{ onEvent: (evt) => firstEvents.push(evt) }}
);
const firstBubble = firstEvents.find((e) => e.event === 'bubble')?.data?.message;
assert.ok(firstBubble && firstBubble.id, 'real server returns persisted assistant bubble id');
assert.equal(firstBubble.content, '贝尔法斯特收到，指挥官。');

const secondEvents = [];
await client.sendMessageStream(
  {{ id: 'dm:belfast', type: 'direct', character_id: 'belfast' }},
  {{
    content: '好的，谢谢',
    character_id: 'belfast',
    reply_to_message_id: firstBubble.id,
  }},
  {{ onEvent: (evt) => secondEvents.push(evt) }}
);
assert.ok(secondEvents.some((e) => e.event === 'turn_done'));

// 4. Reload persisted history from real SQLite and resolve quote box from reply_to_message_id.
const reloaded = (await client.fetchMessages('dm:belfast')).map((m) =>
  normalizeMessage(m, 'dm:belfast')
);
const quotedMsg = reloaded.find((m) => m.reply_to_id === firstBubble.id);
assert.ok(quotedMsg, 'real server persists reply_to_message_id across reload');
assert.equal(quotedMsg.reply_to_text, null, 'real server does not embed reply_to_text');

const messagesById = new Map(reloaded.map((m) => [m.id, m]));
const resolved = resolveReplyQuote(quotedMsg, messagesById, charsById, {{ title: '贝尔法斯特' }});
assert.deepEqual(resolved, {{
  sender: '贝尔法斯特',
  text: '贝尔法斯特收到，指挥官。',
}});

// 5. Missing quote target resolves to fallback placeholder.
const missingResolved = resolveReplyQuote(
  {{ reply_to_id: 'msg:not-loaded', reply_to_text: null, reply_to_sender: null }},
  messagesById,
  charsById,
  {{ title: '贝尔法斯特' }}
);
assert.deepEqual(missingResolved, {{
  sender: '引用消息',
  text: '原消息已不可见',
}});
console.log('REAL_STAGE1_E2E_OK');
"""
        run_path = tmp_path / "run_real_stage1_e2e.mjs"
        run_path.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [node_bin, str(run_path)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"Real Stage 1 E2E failed:\n{result.stdout}\n{result.stderr}"
        assert "REAL_STAGE1_E2E_OK" in result.stdout
    finally:
        uv_server.should_exit = True
        api_thread.join(timeout=5)
        pwa_server.shutdown()
        pwa_server.server_close()
        pwa_thread.join(timeout=2)


def test_pwa_directory_passes_repository_material_guard() -> None:
    violations = scan_paths(REPO_ROOT, tracked_paths(REPO_ROOT))
    assert violations == []
