# server

> 创建日期：2026-09-27 ｜ 最后更新：2026-12-18 ｜ 版本：v0.5

`server/` 包含 **Juus Companion v0.5 大脑服务**（FastAPI + SQLite + SSE），负责：

- **SQLite 真源存储**（`juus_server/store.py`）：覆盖 `characters`、`conversations`（`direct` / `group`）、`memberships`、`messages`（含 `turn_id` / `bubble_index` / 已读状态）、`secretary_state`（当班秘书舰配置）、`settings`、`character_relationships`（角色间轻量关系）、`proactive_configs` / `proactive_states`（主动冒泡策略与退避状态）以及 `delivery_ledger`（投递确认账本）。
- **首批 5 位主力舰娘去酒馆腔人设**（`juus_server/personas.py`）：贝尔法斯特、企业、乌尔里希·冯·胡滕、奇尔沙治、莫斯科（纯手写合成写作约束，不含游戏原文或资产；头像按需从本地 gitignore 的 `data/avatars/` 加载）。
- **无 LLM 规则群聊导演与防复读**（`juus_server/director.py`）：纯规则打分选人（`@提及` / 点名 / 引用回复 / 话题兴趣词 / 话痨度 / 睡眠状态 / 最近发言冷却 + 确定性随机种子），角色互回采用衰减预算（每轮最多 3 步）并支持 `SKIP`；过滤「同意楼上/+1/总结一下」等水话及相似度 ≥ 0.55 的撞车气泡；按 `(群, 角色)` 维护独立不可变 Prompt 前缀缓存。
- **确定性伪随机作息**（`juus_server/schedule.py`）：按「角色种子 + 日期」无写库生成每日起床/忙碌/空闲/睡眠时间块（重启一致），将当前时段与「刚被吵醒/刚忙完」等简短备注注入当轮系统提示。
- **防骚扰主动冒泡与 ntfy 必达推送**（`juus_server/proactive.py`、`juus_server/push.py`）：按角色独立开关、免打扰时段、每日上限、`2^未回次数` 指数退避、连发 4 次未回自动安静；仅接受真实陪伴由头（挂机事件 / 天气变化 / 轻问候 / JUUs 动态），不抢占主助手强提醒闹钟；接通自建 ntfy 唤醒推送（不附带私密正文）与服务端游标补齐账本。
- **当班秘书舰只读查挂机**（`juus_server/game_status.py`，可选）：设置 `JUUS_AZURPILOT_MCP_URL` 后，当班秘书舰在单聊里每轮读一次 AzurPilot 的 `azurpilot_get_context`，以白话备注写进系统提示；读不到时让她直说。服务端只调用这一个只读工具，模型拿不到任何工具，因此聊天内容不能操作游戏；其他舰娘和群聊都看不到。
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
- `GET /api/v1/characters/{id}/schedule`（每日确定性作息时间块与当前状态备注）
- `GET /api/v1/relationships`、`PUT /api/v1/relationships/{char_a}/{char_b}`（角色间热络度/互损度/共同梗）
- `GET /api/v1/proactive/configs`、`PATCH /api/v1/proactive/configs/{id}`、`GET /api/v1/proactive/state/{id}`、`POST /api/v1/proactive/trigger`
- `GET /api/v1/deliveries`（游标补齐）、`PUT /api/v1/deliveries/{id}/ack`、`POST /api/v1/deliveries/ack`、`POST /api/v1/deliveries/retry`
