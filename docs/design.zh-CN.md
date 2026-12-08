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
- `config.json`：可选 JSON 配置文件（可自定义 `visual_capture` 目标应用清单、去重阈值与 OCR 调度策略；Phase 3 的 `privacy` 排除/脱敏规则与 `llm` 多模型路由）。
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

仅由 Python `memex` 包维护。所有时间戳列均为 `INTEGER NOT NULL` 的 Unix 毫秒时间戳。

- `cursors(name TEXT PRIMARY KEY, last_event_id INTEGER NOT NULL, updated_ts INTEGER NOT NULL)` —— `events` 游标供 L1 使用，`l2_sessions` 游标供 L2 使用。
- `sessions(id INTEGER PRIMARY KEY, start_ts INTEGER NOT NULL, end_ts INTEGER NOT NULL, title TEXT, summary TEXT, project TEXT, people_json TEXT, decisions_json TEXT, open_questions_json TEXT, source_event_ids_json TEXT, created_ts INTEGER NOT NULL)`
- `memories(id INTEGER PRIMARY KEY, category TEXT, key TEXT, content TEXT, confidence REAL, source_session_ids_json TEXT, created_ts INTEGER NOT NULL, updated_ts INTEGER NOT NULL)`
- `patterns(id INTEGER PRIMARY KEY, period_start_ts INTEGER NOT NULL, period_end_ts INTEGER NOT NULL, pattern_type TEXT, label TEXT, metrics_json TEXT, created_ts INTEGER NOT NULL)`
- `digest_runs(id INTEGER PRIMARY KEY, started_ts INTEGER NOT NULL, finished_ts INTEGER NOT NULL, tier TEXT, model TEXT, cursor_before INTEGER, cursor_after INTEGER, events_scanned INTEGER, chunks INTEGER, raw_chars INTEGER, compacted_chars INTEGER, compression_ratio REAL, prompt_tokens INTEGER, completion_tokens INTEGER, status TEXT, error TEXT)`
- 标准 FTS5 索引 `sessions_fts` / `memories_fts`，以及面向 CJK 的 trigram FTS5 索引 `sessions_fts_trigram` / `memories_fts_trigram`，均由 `AFTER INSERT/UPDATE/DELETE` 触发器维护。

`digest_runs` 是压缩过程的可观测性账本：记录每次 L1/L2 运行的 `raw_chars -> compacted_chars -> compression_ratio`、提示/补全 token 用量、实际模型、游标推进情况与状态。完整 DDL 见 [schema.sql](schema.sql)。

---

## 7. Phase 3：云端 LLM 消化、长期记忆整合与调度

Phase 3 将原游标驱动的冷路径升级为双层云端 LLM 管线。原始事件**绝不**直接发送给模型服务商：每个 chunk 必须先经过五层压缩与降噪管线。

### 7.1 双层消化

- **L1 —— 每小时增量消化（`memex digest`）**：从 `events` 游标之后读取 `raw.db` 新事件，折叠为压缩后的 chunk，交给 L1 模型生成会话摘要，并把 `sessions`、`daily_activity` 模式与 `digest_runs` 指标写入 `memory.db`。
  - `--dry-run`：只预览摘要，不落库。
  - `--show-compaction`：打印各来源的原始/压缩后大小、压缩比以及最终打包的 prompt。
- **L2 —— 每日长期记忆整合（`memex consolidate`）**：从 `l2_sessions` 游标之后读取新会话，并结合相关的既有长期记忆，让 L2 模型输出针对长期记忆（`project`、`decision`、`person`、`preference`、`habit`、`open_question`）的 `add` / `update` / `deprecate` 操作，以及一条 `daily_digest` 模式。LLM 调用失败时，L2 **绝不推进** `l2_sessions` 游标，下次运行自动重试。

### 7.2 五层压缩与降噪管线

- **Layer 1 —— 隐私脱敏与排除网关**：
  - 内置系统/敏感应用 denylist：`loginwindow`、`SecurityAgentHelper`、`UserNotificationCenter`、`Lark Helper`、`1Password`、`Keychain Access` 等。
  - 可在 `~/.memex/config.json` 的 `privacy` 下配置 `excluded_apps`、`excluded_domains`、`excluded_keywords`。
  - 内置密钥/令牌/PII 脱敏：`sk-*` API Key、`ghp_*` GitHub Token、`AKIA*` AWS Key、`AIza*` Google Key、`Bearer` / JWT、PEM 私钥、URL query 中的 `secret` / `token` / password 参数，以及 CLI 的 password 参数，统一替换为 `[REDACTED:<type>]`。
- **Layer 2 —— 分来源语义事件折叠**：
  - `system/app_focus`：由 `activity_spans` 焦点摘要替代（过滤空闲、锁屏与 `<3s` 抖动），可去除约 70% 的原始事件噪声。
  - `browser`（`page_visit` + `page_content`）：过滤 `chrome://`、`about:`、新标签页与 OAuth 跳转；同一 chunk 内按归一化 URL 合并；对 16KB 的 `page_content` 去除导航/页脚/模板噪声，并按每页约 400–600 字符的预算打包关键段落。
  - `terminal/cmd_exec`：丢弃独立的低信息量导航命令（`ls`、`cd`、`pwd`、`clear`），合并连续重复命令（例如 `pytest` ×5，取最后一次 `exit=0`），保留 git/build/deploy/失败命令。
  - `clipboard`：chunk 内去重，丢弃少于 4 个字符的条目，并折叠同一 chunk 中已被 terminal/browser 覆盖的复制内容。
  - `im/screen_ocr`：剥离 IM 界面噪声（飞书/钉钉/Slack 侧边栏标签、孤立时间戳、`99+` 未读角标、`<=2` 字符碎屑），按 `(app, window_title)` 分组，并跨帧做行级去重。
- **Layer 3 —— 智能切块 + 静默窗口**：
  - 采用 10 分钟静默窗口（settle window），避免正在进行的连续工作被从中间切断。
  - 空 chunk 短路：折叠后若已无有效语义信号，直接推进游标而不调用 LLM。
  - 对超过最大时长（90 分钟）或 token 预算的 chunk 做软切分。
- **Layer 4 —— 预算化 Prompt 打包**：
  - 每个 chunk 默认约 3500 token 预算。
  - 优先级：IM / terminal / browser 正文优先，其次 clipboard，最后焦点摘要。
  - 超限时按来源分别截断，而不是整源丢弃。
- **Layer 5 —— 压缩可观测性**：
  - 每次运行将 `raw_chars -> compacted_chars -> compression_ratio` 以及提示/补全 token 用量记录到 `memory.db` 的 `digest_runs`。

### 7.3 多模型路由

在 `~/.memex/config.json` 中配置云端模型：

```json
{
  "llm": {
    "profiles": {
      "fast": {
        "base_url": "https://api.example.com/v1",
        "api_key_env": "MEMEX_LLM_API_KEY_FAST",
        "model": "fast-model"
      },
      "strong": {
        "base_url": "https://api.example.com/v1",
        "api_key_env": "MEMEX_LLM_API_KEY_STRONG",
        "model": "strong-model"
      }
    },
    "l1_models": ["fast"],
    "l2_models": ["strong", "fast"]
  }
}
```

- 按 `l1_models` / `l2_models` 的顺序依次尝试 profile，遇到超时、HTTP 429 或 5xx 自动降级到下一个。
- L1 的所有 profile 都失败时，回退到本地启发式摘要器。
- L2 在 LLM 调用失败时不推进 `l2_sessions` 游标，下次运行重试。
- 仍支持单端点场景的环境变量覆盖：`MEMEX_LLM_API_KEY`、`MEMEX_LLM_BASE_URL`、`MEMEX_LLM_MODEL`。

### 7.4 CJK 友好检索（暂不引入向量）

`memory.db` 保留标准 FTS5 索引（`sessions_fts`、`memories_fts`），并新增 FTS5 **trigram** 虚拟表（`sessions_fts_trigram`、`memories_fts_trigram`），使中文/日文/韩文的子串与短查询无需分词器也能命中。检索仍可叠加 `category`、`project` 与 `time_range` 结构化过滤。向量检索暂不引入。

### 7.5 定时调度

`memex schedule install|status|uninstall` 管理两个轻量级 `ProcessType=Background` LaunchAgent：

- `com.memex.digest-l1`：每小时执行，`StartInterval=3600`，运行 `memex digest`。
- `com.memex.digest-l2`：每天 23:30 执行，`StartCalendarInterval`，运行 `memex consolidate`。

两个任务均使用文件锁做重入保护，避免上一次长时间运行尚未结束时被下一次调度重叠执行。

---

## 8. 分阶段演进路线

- **Phase 1（已完成）**：Swift `memex-daemon`（工作区/AX/剪贴板/活动片段 + Unix Socket + HTTP + 批量 SQLite WAL/FTS5）、Zsh Hook、Chrome/Arc MV3 扩展、Python CLI + MCP Server + `memory.db` 消化框架。
- **Phase 2（已完成）**：可配置的办公/IM 软件（飞书 / 钉钉 / Slack）事件触发单窗口截屏（`ScreenCaptureKit` + 内存 64-bit dHash 去重）+ 插电/空闲调度的 Apple Vision 本地 OCR + 行级增量去重 + OCR 后即删图。
- **Phase 3（已完成）**：双层云端 LLM 消化（L1 `memex digest` + L2 `memex consolidate`）、五层隐私/压缩管线、多模型路由、CJK trigram 检索、`digest_runs` 可观测性与 LaunchAgent 定时调度。
