# 啾信 JUUs Companion PWA 前端

> 创建日期：2026-12-18 ｜ 最后更新：2026-12-18 ｜ 版本：v0.5

本目录提供 `juus-companion` 的第一版正式 Web/PWA 客户端，采用原生 ES Module + CSS Custom Properties 构建，零构建工具、零第三方图片/音频资源进仓，满足 `tools/check_repository_guard.py` 开源守卫。

## 布局与设备适配

- **Galaxy Z Fold 7 展开 / 桌面端（视口宽度 ≥ 680px）**：双栏布局（左侧会话列表 + 右侧聊天区）。
- **Galaxy Z Fold 7 合上外屏 / 手机窄屏（视口宽度 < 680px）**：自动切换单栏视图，点击会话切入聊天页，顶部返回键切回列表。
- **PWA 安装与安全区**：提供 `manifest.json` 与 `sw.js`（外壳缓存，跳过 `/api/`、`/v1/`、`/avatars/` 与 SSE 流），适配 `env(safe-area-inset-*)` 与移动端软键盘弹出（`100dvh` + `interactive-widget=resizes-content` + `visualViewport` 贴底）。

## 核心功能

- **左侧会话栏**：单聊 + 小群混合列表、未读红点、置顶「当班秘书舰」标识与快捷切换横幅、最后一条消息预览与时间、会话筛选。
- **右侧聊天区**：顶部角色名与「对方正在输入…」动态态、短气泡流（按服务端 `delay_ms` 逐条弹出）、已读标记、引用回复、小群 `@提及` 选择器与成员快捷条、本会话消息搜索。
- **头像安全加载**：优先请求服务端 `/avatars/<character_id>`（由服务端读取 gitignore 的 `data/avatars/`）；若用户未导入本地官图或加载失败，自动优雅降级为高辨识度舰娘阵营色首字母/徽章占位。
- **设置与快捷操作**：切换「当班秘书舰」、新建 2~5 人小群、单会话清空与 JSON 导出、JUUs 浅色 / 港区深色双主题切换、自定义后端地址。

## 与 Stage 1 服务端接口对接

前端 `pwa/src/api.js` 支持同源或自定义 `baseUrl`，并兼容主路由与 `/v1/*` 草案回退：

| 能力 | 主路由 | 兼容回退 |
| --- | --- | --- |
| 初始化数据 | `GET /api/v1/bootstrap` | `GET /api/bootstrap` 及拆分接口（`/api/v1/characters` 等） |
| 消息历史 | `GET /api/v1/conversations/{id}/messages` | `GET /api/conversations/{id}/messages`、`/v1/conversations/{id}/messages` |
| 发消息（SSE / JSON） | `POST /api/v1/conversations/{id}/messages?stream=true` | `POST /api/conversations/{id}/messages/stream`、`/api/conversations/{id}/messages` |
| 创建小群 | `POST /api/v1/conversations` | `POST /api/conversations/group`、`POST /api/groups` |
| 切换当班秘书舰 | `PUT /api/v1/secretary` | `PUT /api/secretary`、`PUT /api/settings/secretary` |
| 清空会话 / 标记已读 | `DELETE /api/v1/conversations/{id}/messages`、`POST /api/v1/conversations/{id}/read` | `DELETE /api/conversations/{id}/messages`、`POST /api/conversations/{id}/clear` |
| 本地头像 | `GET /api/v1/characters/{id}/avatar` | `GET /avatars/{id}`（读取 gitignore 的 `data/avatars/`） |

SSE 事件约定：完整对齐 Stage 1 服务端（PX-3259），支持 `user_message`、`read`、`typing`（`is_typing`）、`bubble`（`typing_delay_ms` + `message`）、`turn_done` / `done`、`turn_cancelled` 与 `error`。

## 本地运行与回归测试

```sh
# 仅启动 PWA 静态托管与本地头像服务（用于对接独立后端）
uv run python -m juus_server.pwa_host --host 127.0.0.1 --port 8766

# 运行前端单元与交互回归测试
node tests/test_pwa_ui.mjs

# 运行端到端测试（含本地 SQLite 持久化、SSE 流、刷新恢复与仓库守卫）
uv run pytest tests/test_pwa_e2e.py -q
uv run python tools/check_repository_guard.py
```

## 开源声明与致谢

非官方同人项目，与碧蓝航线官方无关。PWA 骨架与 SSE 流式交互设计参考了 MIT 协议项目 `tjing9430/cc-companion-app` 的结构思路，代码为本项目独立实现，仓库不含任何游戏原文、立绘、头像或音频素材。
