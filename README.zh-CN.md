# Memex

[English](README.md) | **简体中文**

一个面向 macOS 的极轻、IO 友好、日常无感的个人行为与记忆记录系统 —— 以 **AI-first** 为设计理念，原始数据为 AI / MCP 查询而结构化存储，人类需要回顾时直接问 AI 即可。

## 架构概览

- **`daemon/`** — 原生 macOS Swift 6 守护进程（`memex-daemon`，零第三方依赖）：
  - 事件驱动监听前台应用、窗口标题（基于辅助功能 API，未授权时自动降级）、空闲状态与剪贴板变更。
  - 办公/IM 软件（**飞书 / 钉钉 / Slack**，可通过 `~/.memex/config.json` 扩展）事件触发单窗口轻截屏（`ScreenCaptureKit` + 内存 64-bit dHash 去重）+ 插电/空闲时运行的 Apple Vision 本地 OCR（行级增量去重，OCR 完成后自动删图）。
  - 在内存中将连续焦点实时合并为 `activity_spans`。
  - 单写者 SQLite WAL + FTS5（`~/.memex/raw.db`），每 10 秒或每 50 条批量落盘，极低 CPU/IO 开销（稳态 CPU `~0%`，内存 `~15 MB`）。
  - 暴露本地 Unix Domain Socket（`~/.memex/memex.sock`）和回环 HTTP 接口（`127.0.0.1:41937`）供外部采集器推送事件。
- **`integrations/zsh/`** — 零阻塞 Zsh Hook（`preexec`/`precmd`，耗时 ~1ms，纯 zsh 检测 git 信息与 JSON 转义）。
- **`integrations/browser/`** — 零构建步骤的 Chrome / Arc Manifest V3 扩展，记录标签页实际停留时长及可读正文。
- **`python/`** — 由 `uv` 管理的 Python 包（`memex` CLI + `memex-mcp` stdio MCP Server + 冷路径消化 Worker，派生记忆写入 `~/.memex/memory.db`）：
  - Phase 3 在每次云端 LLM 调用前执行五层隐私/压缩管线。
  - L1 每小时 `memex digest`（会话 + 每日活动），L2 每日 `memex consolidate`（长期记忆 add/update/deprecate）。
  - 多模型路由、CJK trigram FTS5 检索与 LaunchAgent 定时调度（`memex schedule`）。

完整架构与数据契约见 [docs/design.zh-CN.md](docs/design.zh-CN.md) 和 [docs/schema.sql](docs/schema.sql)。

---

## 快速开始

### 1. 编译并运行 Swift 守护进程

```bash
cd daemon
swift build -c release
./.build/release/memex-daemon
```

可选：参考 `daemon/com.memex.daemon.plist.template` 配置为 macOS LaunchAgent 开机后台常驻。

> 提示：在 `系统设置 → 隐私与安全性` 中为 `memex-daemon` 分别授予**辅助功能**（记录窗口标题）与**屏幕录制**（Phase 2 飞书/钉钉/Slack 窗口 OCR）权限即可启用完整采集；未授权时均会自动降级，不影响其他模块运行。

### 2. 启用 Zsh Hook

```bash
./integrations/zsh/install.sh --dry-run   # 预览将写入 ~/.zshrc 的内容
./integrations/zsh/install.sh             # 写入 ~/.zshrc
source ~/.zshrc
```

### 3. 加载浏览器扩展（Chrome / Arc）

1. 打开 `chrome://extensions`（或 `arc://extensions`）。
2. 开启右上角**开发者模式**。
3. 点击**加载已解压的扩展程序**，选择 `integrations/browser/` 目录。

### 4. 通过 CLI 查询或接入 AI 客户端（MCP）

```bash
cd python
uv sync
uv run memex status
uv run memex timeline --hours 24
uv run memex search "关键词"
uv run memex stats --hours 24
uv run memex ocr-flush
uv run memex digest
uv run memex digest --dry-run --show-compaction
uv run memex consolidate
uv run memex schedule install     # 也可用 status / uninstall
```

`memex digest --show-compaction` 会在 L1 LLM 调用前打印各来源的原始/压缩后大小、压缩比与最终打包的 prompt。

也可以用 `uv tool install --editable ./python` 将 `memex` 和 `memex-mcp` 安装到全局 PATH。

在支持 MCP 的 AI 客户端中配置 stdio 服务：

```json
{
  "mcpServers": {
    "memex": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/memex/python", "memex-mcp"]
    }
  }
}
```

### 5. 配置 Phase 3 LLM 路由与定时调度

Phase 3 通过 `~/.memex/config.json` 中的有序模型 profile 工作：

```json
{
  "privacy": {
    "excluded_apps": ["com.apple.keychainaccess"],
    "excluded_domains": ["bank.example.com"],
    "excluded_keywords": [" confidential "]
  },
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
  },
  "daily_report": {
    "enabled": false,
    "output_dir": "~/.memex/reports",
    "template_path": ""
  }
}
```

- L1 `memex digest` 每小时运行，写入会话、`daily_activity` 模式与 `digest_runs` 指标。
- L2 `memex consolidate` 每日运行，通过 `l2_sessions` 游标消费新会话，执行长期记忆 add/update/deprecate 操作并写入 `daily_digest` 模式（包含连贯的 `narrative` 今日回顾）。
- 可选 HTML 日报（`daily_report.enabled: true`，或简写 `"daily_report": true`）：仅在 L2 实际消费了新会话并成功完成时，自动输出离线单文件 `<output_dir>/YYYY-MM-DD.html`（若当天未触发 L2、执行失败或为 `dry-run` 则不生成）。可通过 `template_path` 指定自定义 HTML 模板，支持 `{{date}}`、`{{title}}`、`{{summary}}`、`{{narrative_html}}`、`{{highlights_html}}`、`{{open_questions_html}}`、`{{sessions_html}}`、`{{memories_html}}`、`{{apps_html}}`、`{{report_json}}` 等占位符。
- profile 按顺序尝试，遇到超时 / 429 / 5xx 自动降级；L1 全部失败时回退本地启发式摘要，L2 在 LLM 失败时不推进游标。
- 单端点场景仍可使用 `MEMEX_LLM_API_KEY`、`MEMEX_LLM_BASE_URL`、`MEMEX_LLM_MODEL`。

安装两个轻量后台 LaunchAgent（每小时 `com.memex.digest-l1` 与每天 23:30 的 `com.memex.digest-l2`，均带文件锁重入保护）：

```bash
uv run memex schedule install
uv run memex schedule status
uv run memex schedule uninstall
```

---

## 演进路线

- **Phase 1（已完成）**：Swift 守护进程（`raw.db`、活动片段、Unix Socket + HTTP）、Zsh Hook、浏览器扩展、Python CLI + MCP Server。
- **Phase 2（已完成）**：可配置的飞书 / 钉钉 / Slack 视觉采集（`ScreenCaptureKit` + dHash 去重 + 插电/空闲调度的 Apple Vision 本地 OCR）。
- **Phase 3（已完成）**：云端 LLM 消化与五层隐私/压缩管线、L1/L2 双层整合、多模型路由、CJK trigram FTS5 检索、`digest_runs` 可观测性与 LaunchAgent 定时调度。

---

## 运行测试

```bash
# Swift 守护进程（139 个测试）
cd daemon && make test

# Zsh Hook 测试
./integrations/zsh/test_zsh_hook.sh

# Python CLI / MCP / Worker（236 个测试）
cd python && uv run pytest -v

# 跨模块端到端集成测试
./scripts/e2e_test.sh
```
