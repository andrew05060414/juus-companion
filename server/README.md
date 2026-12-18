# server

> 创建日期：2026-09-27 ｜ 最后更新：2026-12-18 ｜ 版本：v0.5

`server/` 包含 **Juus Companion v0.5 大脑服务**（FastAPI + SQLite + SSE），负责：

- **SQLite 真源存储**（`juus_server/store.py`）：覆盖 `characters`、`conversations`（`direct` / `group`）、`memberships`、`messages`（含 `turn_id` / `bubble_index` / 已读状态）、`secretary_state`（当班秘书舰配置）与 `settings`。
- **首批 5 位主力舰娘去酒馆腔人设**（`juus_server/personas.py`）：贝尔法斯特、企业、乌尔里希·冯·胡滕、奇尔沙治、莫斯科（纯手写合成写作约束，不含游戏原文或资产；头像按需从本地 gitignore 的 `data/avatars/` 加载）。
- **类微信防抢话连发聚合与中途插话打断**（`juus_server/chat_engine.py`）：短时间连续发送多条消息会等待静默防抖窗口后合并为一轮推理；若模型生成中途用户再次插话，会取消旧生成并合并重答。
- **去 AI 味短气泡后处理**（`juus_server/bubbles.py`）：在保留既有 `parse_bubbles` 纯标准库协议（见 [`ADR-0006`](../docs/decisions/ADR-0006-bubble-protocol.md)）的基础上新增 `shape_reply` 与 `compute_typing_delay_ms`，支持 `<bubble>` 与 `//` 双格式、剥离 Markdown / 客服腔 / 星号与括号动作、保护代码块与链接，并按字数计算打字延迟。
- **OpenAI 兼容异步网关**（`juus_server/gateway.py`）：默认兼容本机 Magpie 或任意 OpenAI 兼容 `/v1/chat/completions`，通过环境变量配置，仓库不硬编码任何密钥或地址。

## 本地启动

```bash
uv sync --dev
uv run --env-file .env python -m juus_server
```

默认监听 `http://127.0.0.1:8000`，主要接口：

- `GET /api/v1/health`、`GET /api/v1/bootstrap`
- `GET /api/v1/characters`、`GET /api/v1/characters/{id}/avatar`
- `GET /api/v1/conversations`、`POST /api/v1/conversations`（新建 2~5 人小群）
- `GET/POST/DELETE /api/v1/conversations/{id}/messages`、`GET /api/v1/conversations/{id}/export`、`POST /api/v1/conversations/{id}/read`
- `GET /api/v1/conversations/{id}/events`、`GET /api/v1/events`（SSE：`user_message` / `read` / `typing` / `bubble` / `turn_done` / `turn_cancelled` / `error`）
- `GET/PUT /api/v1/secretary`、`GET/PATCH /api/v1/settings`
