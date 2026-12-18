from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import urllib.error
import urllib.request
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
                    read_at TEXT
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
                    "SELECT id, conversation_id, role, sender_id, sender_name, content, created_at, read_at "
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
                conn.execute(
                    "INSERT INTO messages VALUES (?, ?, 'user', 'user', '指挥官', ?, '2026-12-18T12:00:00Z', '2026-12-18T12:00:01Z')",
                    (user_id, conv_id, payload["content"]),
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
                        "INSERT INTO messages VALUES (?, ?, 'assistant', ?, ?, ?, ?, NULL)",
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
    assert "Summary: 6/6 passed" in result.stdout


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
        script = f"""
import assert from 'node:assert/strict';
import {{ createJuusApiClient }} from {json.dumps(api_module_url)};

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

// 2. Create group + send group SSE message
const group = await api.createGroup({{ title: '港区夜茶', character_ids: ['belfast', 'ulrich'] }});
const groupEvents = [];
await api.sendMessageStream(
  group,
  {{ content: '@乌尔里希·冯·胡滕 今晚放什么唱片', client_message_id: 'e2e-group-1' }},
  {{ onEvent: (evt) => groupEvents.push(evt) }}
);
assert.equal(groupEvents.filter((e) => e.event === 'bubble').length, 2);

// 3. Simulate reload: fetch persisted history from SQLite
const directHistory = await api.fetchMessages('dm:belfast');
const groupHistory = await api.fetchMessages(group.id);
assert.equal(directHistory.length, 3);
assert.equal(groupHistory.length, 3);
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


def test_pwa_directory_passes_repository_material_guard() -> None:
    violations = scan_paths(REPO_ROOT, tracked_paths(REPO_ROOT))
    assert violations == []
