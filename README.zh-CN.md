# Memex

[English](README.md) | **简体中文**

> **给你的 AI 助手装上真正的「个人长期记忆」。**
> Memex 在 macOS 后台无感记录你的真实工作上下文（应用与窗口、终端命令、网页研究、剪贴板、IM 窗口），在本地完成 90%+ 降噪与隐私脱敏，沉淀为可供 AI（MCP）随时检索的结构化记忆，并可选在每晚自动生成一份暗夜 Bento 离线 HTML 日报。

- **本地优先 & 隐私优先**：所有原始与派生数据都在本机 `~/.memex/`（SQLite WAL + FTS5）。在任何文本发往云端 LLM 之前，自动过滤敏感应用/域名/关键词，并对 API Key、Token、私钥等凭据做正则脱敏。
- **极致轻量 & 日常无感**：原生 Swift 6 守护进程（零第三方依赖），稳态 `~0% CPU / ~15 MB 内存`，批量落盘，且**锁屏 / 休眠时自动暂停、绝不录制锁屏时间**。
- **AI-First，而非又一个需要你手动维护的看板**：不需要每天去翻复杂的仪表盘——需要回忆时直接问你的 AI，晚上扫一眼 1 分钟的 HTML 日报即可。

---

## 这些数据能帮你做什么？

### 1. 随时向 AI 提问，秒级找回任何工作上下文（通过 MCP）
把 `memex-mcp` 接入 Claude、Cursor、Antigravity、OpenCode、Kimi 等任意支持 MCP 的 AI 客户端。以后不用每次新开对话都从头解释背景，直接问：

- *「我今天到底做了哪些事？还有哪些没收尾的待办？」*
- *「昨天下午排查那个 Docker / sudo 预检报错时，我最后跑了哪条修复命令？」*
- *「今天上午在飞书里和团队同学敲定了哪几条交付结论？」*
- *「帮我整理一下最近一周在 `deploy-cli` 项目上踩过的所有坑和对应的解决方案。」*

### 2. 告别手写日报、周报和绩效复盘
Memex 每小时（L1）把零散行为提炼为清晰的工作片段，每晚（L2）自动更新你的长期记忆图谱（项目、决策、协作人、待解问题、偏好），并可一键开启**暗夜 Bento 离线 HTML 日报**（`~/.memex/reports/YYYY-MM-DD.html`）——**一件事一条、不堆长段**，支持按项目/记忆类别交互筛选，也支持完全自定义 HTML 模板。
到了周五要写周报或季度复盘？直接让 AI 基于 `memory.db` 一键生成初稿。

### 3. 开完会 / 周一早上，3 秒钟恢复工作断点
经常被打断、切换上下文后忘了做到哪一步？Memex 会持续记录你正在推进的项目、刚做出的关键决策（`decisions`）以及悬而未决的问题（`open_questions`），随时让 AI 帮你无缝接上断点。

### 4. 真实诚实的个人时间与专注度复盘
锁屏和休眠不会被误算成工作时间，你可以随时看到自己每天真实的活跃时长、各个应用与项目的耗时分布、高频终端命令以及高频查阅的文档域名，看清时间真正花在了哪里。

### 5. 只聚焦「你亲手做的事」，不被群聊噪音淹没
飞书/钉钉/Slack 群里路过扫了一眼、自己根本没发言的讨论，以及刷新闻、每日答题等低价值浏览，都会在压缩与消化阶段自动降权过滤——确保沉淀进长期记忆和日报的，都是真正属于你的工作主线。

---

## 工作原理

```text
macOS 行为采集（原生 Swift 6 守护进程，~0% CPU，锁屏自动暂停）
  ├─ 前台应用 / 窗口标题 + 剪贴板
  ├─ Zsh Hook（~1ms 零阻塞，记录命令 + git 仓库 + 退出码）
  ├─ Chrome / Arc 扩展（记录标签页真实停留时长 + 可读正文）
  └─ 可选 IM 窗口 OCR（飞书 / 钉钉 / Slack，Apple Vision 本地识别，识别完即删图）
        │
        ▼
  ~/.memex/raw.db  （本地 SQLite WAL + FTS5）
        │
        ▼  本地五层隐私脱敏 + 压缩漏斗（实测降噪 90%–95%，自动脱敏凭据）
        │
  L1 每小时消化  ──►  工作片段 sessions + 每日行为统计 daily_activity
  L2 每日整合    ──►  长期记忆图谱 memories + 今日回顾 daily_digest + 可选 Bento HTML 日报
        │
        ▼
  ~/.memex/memory.db  ◄──  你的 AI 助手（memex-mcp） & 命令行（memex）
```

---

## 快速开始

### 1. 编译并运行 Swift 守护进程

```bash
cd daemon
swift build -c release
./.build/release/memex-daemon
```

可选：参考 `daemon/com.memex.daemon.plist.template` 配置为 macOS LaunchAgent 开机后台常驻。

> **权限说明**：在 `系统设置 → 隐私与安全性` 中为 `memex-daemon` 分别授予**辅助功能**（记录窗口标题）与**屏幕录制**（可选：飞书/钉钉/Slack 窗口 OCR）权限即可启用完整采集；未授权时均会自动降级，不影响其他模块。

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
uv run memex digest --dry-run --show-compaction
uv run memex digest
uv run memex consolidate
uv run memex schedule install     # 也可用 status / uninstall
```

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

### 5. 配置云端 LLM 路由、隐私过滤与 HTML 日报

创建 `~/.memex/config.json`（建议执行 `chmod 600 ~/.memex/config.json`）：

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
    "enabled": true,
    "output_dir": "~/.memex/reports",
    "template_path": ""
  }
}
```

- **多模型自动降级**：按配置顺序尝试模型，遇超时 / 429 / 5xx 自动切换；L1 全部失败时回退本地启发式摘要，L2 失败时不推进游标。单模型场景也兼容 `MEMEX_LLM_API_KEY`、`MEMEX_LLM_BASE_URL`、`MEMEX_LLM_MODEL` 环境变量。
- **可选暗夜 Bento HTML 日报**：通过 `"daily_report": {"enabled": true}`（或简写 `"daily_report": true`）开启；**仅在 L2 实际消费了新会话并成功完成时生成** `<output_dir>/YYYY-MM-DD.html`。支持通过 `template_path` 指定你自己的 HTML 模板，可用占位符：`{{date}}`、`{{title}}`、`{{summary}}`、`{{narrative_html}}`、`{{highlights_html}}`、`{{open_questions_html}}`、`{{sessions_html}}`、`{{memories_html}}`、`{{apps_html}}`、`{{report_json}}`。
- **后台定时调度**：运行 `uv run memex schedule install` 一键注册每小时 `com.memex.digest-l1` 与每天 23:30 的 `com.memex.digest-l2` 两个后台 LaunchAgent（均带 `flock` 文件锁防重入）。

---

## 架构与文档

- **`daemon/`** — 原生 Swift 6 守护进程（`raw.db`、`activity_spans`、锁屏自动暂停、`ScreenCaptureKit` + dHash + Apple Vision 本地 OCR、Unix Socket + 回环 HTTP）。
- **`integrations/zsh/`** — 零阻塞 Zsh `preexec`/`precmd` Hook（~1ms 开销）。
- **`integrations/browser/`** — 零构建 Chrome / Arc Manifest V3 扩展。
- **`python/`** — `memex` CLI、`memex-mcp` stdio 服务、五层隐私/压缩管线、L1/L2 消化 Worker、CJK trigram FTS5 检索、Bento HTML 日报与 LaunchAgent 调度器。

完整设计与数据契约见 [docs/design.zh-CN.md](docs/design.zh-CN.md) 和 [docs/schema.sql](docs/schema.sql)。

---

## 运行测试

```bash
# Swift 守护进程（139 个测试）
cd daemon && make test

# Zsh Hook 测试
./integrations/zsh/test_zsh_hook.sh

# Python CLI / MCP / Worker / Report（237 个测试）
cd python && uv run pytest -v

# 跨模块端到端集成测试
./scripts/e2e_test.sh
```
