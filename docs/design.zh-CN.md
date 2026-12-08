# Memex 架构设计与接口契约

[English](design.md) | **简体中文**

## 1. 目标与设计原则

Memex 是一个面向 macOS 的极轻、IO 友好、日常无感的个人行为与记忆记录系统。

- **核心目标**：
  - **个人 AI 记忆库**：采集终端、浏览器、办公/IM 软件（飞书 / 钉钉 / Slack）与 macOS 工作区的高信噪比上下文，构建可检索、对 AI 友好的长期记忆层。
  - **行为分析与自动化**：记录连续活动片段、上下文切换与高频命令/工作流模式，为后续自动化提供依据。
- **非功能约束**：
  - **无感与轻量**：原生 Swift 守护进程（内存 `< 50MB`，空闲 CPU `~0%`），以事件驱动替代激进轮询。
  - **IO 友好**：单写者 SQLite WAL 模式 + 内存批量缓冲（每 10–15 秒或攒满 50 条事件一次性事务落盘）。
  - **AI 优先**：原始数据以结构化与 FTS5 索引存储，面向 AI / MCP 查询而非手工 UI 浏览。

---

## 2. 系统拓扑

```text
[Zsh Hook]          ── Unix Domain Socket (~/.memex/memex.sock, NDJSON) ──┐
[浏览器扩展]         ── HTTP POST (http://127.0.0.1:41937/v1/events) ──────┼─▶ [memex-daemon (Swift)]
[macOS 工作区/AX/剪贴板] ──────────────────────────────────────────────────┘         │
                                                                                    │ 内存队列批量 WAL 事务写入
                                                                                    ▼
                                                                          ~/.memex/raw.db (SQLite)
                                                                                    │
                                                                                    │ 只读增量游标扫描
                                                                                    ▼
                                                                          [memex worker / CLI / MCP (Python)]
                                                                                    │
                                                                                    ▼
                                                                          ~/.memex/memory.db (SQLite)
```

---

## 3. 数据目录与配置

所有运行时文件均位于 `MEMEX_DATA_DIR`（默认 `~/.memex`）：
- `raw.db`：原始事件流与活动片段库（**仅由 `memex-daemon` 单写者写入**）。
- `memory.db`：派生会话摘要、长期记忆与行为模式库（**仅由 Python `memex` 写入**）。
- `memex.sock`：本地零延迟事件写入的 Unix Domain Socket（供 Zsh Hook 及本地工具使用）。
- `config.json`：可选 JSON 配置文件（可自定义 `visual_capture` 目标应用清单、去重阈值与 OCR 调度策略）。
- `media/`：Phase 2 去重视觉帧临时存储目录（默认 OCR 完成后立即删除图片，仅保留文本）。
- `daemon.log`：守护进程轻量日志。

默认本地 HTTP 监听地址：`127.0.0.1:41937`（可通过 `MEMEX_HTTP_PORT` 配置）。

---

## 4. 采集写入协议契约

Unix Domain Socket（NDJSON，每行一条 JSON）与 HTTP 接口（`POST /v1/events`，支持单条 JSON 对象或 `{"events": [...]}` 批量数组）共用同一事件信封格式：

```json
{
  "ts": 1733627700000,
  "source": "terminal",
  "event_type": "cmd_exec",
  "app": "zsh",
  "context_key": "memex",
  "text_content": "git status\n/Users/thoma/self_codes/memex",
  "payload": {
    "command": "git status",
    "cwd": "/Users/thoma/self_codes/memex",
    "git_repo": "memex",
    "git_branch": "main",
    "exit_code": 0,
    "duration_ms": 42
  }
}
```

字段约定：
- `ts`：可选整数，Unix 毫秒时间戳；省略时由守护进程自动补齐当前时间。
- `source`：必填字符串（`system` | `terminal` | `browser` | `im` | `clipboard`）。
- `event_type`：必填字符串。
- `app`：可选字符串（默认 `""`）。
- `context_key`：可选字符串，用于聚合分组（域名 / git 仓库 / 目录 / 窗口标题，默认 `""`）。
- `text_content`：可选纯文本，用于 FTS5 全文检索（默认 `""`）。
- `payload`：可选 JSON 对象（序列化存入 SQLite `payload_json`，默认 `{}`）。

`memex-daemon` 暴露的 HTTP 接口：
- `GET /health` -> `200 OK`，返回 `{"status":"ok","pid":1234,"buffered_events":0,"uptime_sec":12,"media_frames":{...},"visual_capture":{...}}`
- `POST /v1/events` -> `202 Accepted`，返回 `{"accepted": N}`（同时支持 `OPTIONS` CORS 预检以供浏览器扩展调用）。
- `POST /v1/ocr/flush` -> `200 OK`，返回 `{"processed": N}`（按需立即触发一次待处理 `media_frames` 的 OCR 消化）。

---

## 5. 各采集源事件规范

### `system`（Swift 守护进程）
- `app_focus`：由 `NSWorkspace.didActivateApplicationNotification` 或窗口标题变化触发。
  - `payload`：`{"app_name": "...", "bundle_id": "...", "window_title": "..."}`
- `activity_spans` 表：在内存中实时维护当前 `(app, window_title)` 的连续活动片段，并在切换焦点、空闲状态变化或定时刷盘时落盘。

### `clipboard`（Swift 守护进程）
- `clipboard_copy`：当 `NSPasteboard.general.changeCount` 递增且存在纯文本内容时触发。
  - `text_content`：剪贴板文本（超大内容按 UTF-8 安全截断至 32KB）。
  - `payload`：`{"length": 120, "frontmost_app": "...", "truncated": false}`

### `terminal`（Zsh Hook）
- `cmd_exec`：每条命令结束时在 `precmd` 触发。
  - `context_key`：处于 git 仓库时为仓库名，否则为 `cwd` 目录名。
  - `text_content`：`"<command> [cwd=<cwd> branch=<git_branch> exit=<exit_code>]"`
  - `payload`：`{"command": "...", "cwd": "...", "git_repo": "...", "git_branch": "...", "exit_code": 0, "duration_ms": 120}`

### `browser`（Chrome / Arc MV3 扩展）
- `page_visit`：切换或关闭标签页且实际停留 ≥ 2 秒时触发。
  - `context_key`：域名（如 `github.com`）。
  - `text_content`：`"<title> <url>"`
  - `payload`：`{"url": "...", "title": "...", "domain": "...", "dwell_ms": 15400, "tab_id": 12}`
- `page_content`：在同一页面停留 ≥ 5 秒（或触发复制选中文本）时触发一次。
  - `context_key`：域名。
  - `text_content`：`"<title>\n<extracted_text>"`（上限约 16KB）。
  - `payload`：`{"url": "...", "title": "...", "domain": "...", "char_count": 3200, "trigger": "dwell"}`

### `im`（Swift 守护进程 — Phase 2 办公/IM 视觉采集 + Apple Vision OCR）
- 默认监控应用（可通过 `~/.memex/config.json` 中的 `visual_capture.apps` 自由增删）：
  - **飞书 / Lark**：`com.electron.lark`、`com.electron.lark.iron`、`com.bytedance.lark`
  - **钉钉**：`com.alibaba.DingTalkMac`、`com.alibaba.DingTalkMac.lite`
  - **Slack**：`com.tinyspeck.slackmacgap`
- 采集链路：
  - 仅在目标应用处于前台且用户活跃时，基于 `ScreenCaptureKit` 进行事件触发的**单窗口**轻截屏（切换/换会话防抖 + 交互期间低频保底）。
  - 内存级 64-bit dHash 去重（汉明距离 ≤ 4 直接丢弃，0 磁盘写入）。
  - 仅有效变化帧压缩为 JPEG 落盘至 `~/.memex/media/YYYY-MM-DD/` 并登记到 `media_frames`。
- OCR 消化链路：
  - 在 `.background` 低优先级队列调用 Apple Vision（`VNRecognizeTextRequest`，中英混合），**仅在插电或系统空闲 ≥ 60s 时执行**（也可通过 `POST /v1/ocr/flush` / `memex ocr-flush` 手动触发）。
  - 按 `(app, window_title)` 做行级增量去重，只将新增有效文本写入 `events`（`source = "im"`，`event_type = "screen_ocr"`，`context_key = <window_title>`）。
  - **阅后即焚**：OCR 完成后默认立即删除原图并标记 `media_frames.expired = 1`，仅保留文本。

---

## 6. `memory.db` 数据表（Python 冷路径）

仅由 Python `memex` 包维护：
- `cursors(name TEXT PRIMARY KEY, last_event_id INTEGER, updated_ts INTEGER)`
- `sessions(id INTEGER PRIMARY KEY, start_ts INTEGER, end_ts INTEGER, title TEXT, summary TEXT, project TEXT, people_json TEXT, decisions_json TEXT, open_questions_json TEXT, source_event_ids_json TEXT, created_ts INTEGER)`
- `memories(id INTEGER PRIMARY KEY, category TEXT, key TEXT, content TEXT, confidence REAL, source_session_ids_json TEXT, created_ts INTEGER, updated_ts INTEGER)`
- `patterns(id INTEGER PRIMARY KEY, period_start_ts INTEGER, period_end_ts INTEGER, pattern_type TEXT, label TEXT, metrics_json TEXT, created_ts INTEGER)`

---

## 7. 分阶段演进路线

- **Phase 1（已完成）**：Swift `memex-daemon`（工作区/AX/剪贴板/活动片段 + Unix Socket + HTTP + 批量 SQLite WAL/FTS5）、Zsh Hook、Chrome/Arc MV3 扩展、Python CLI + MCP Server + `memory.db` 消化框架。
- **Phase 2（已完成）**：可配置的办公/IM 软件（飞书 / 钉钉 / Slack）事件触发单窗口截屏（`ScreenCaptureKit` + 内存 64-bit dHash 去重）+ 插电/空闲调度的 Apple Vision 本地 OCR + 行级增量去重 + OCR 后即删图。
- **Phase 3**：云端 LLM 会话摘要、长期实体/决策记忆提炼与自动化工作流模式挖掘。
