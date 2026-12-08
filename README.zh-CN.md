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
- **`python/`** — 由 `uv` 管理的 Python 包（`memex` CLI + `memex-mcp` stdio MCP Server + 冷路径消化 Worker，派生记忆写入 `~/.memex/memory.db`）。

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

如需启用 Phase 3 云端 LLM 摘要提炼，在运行 `memex digest` 前配置环境变量 `MEMEX_LLM_API_KEY`、`MEMEX_LLM_BASE_URL` 和 `MEMEX_LLM_MODEL`。

---

## 运行测试

```bash
# Swift 守护进程（139 个测试）
cd daemon && make test

# Zsh Hook 测试
./integrations/zsh/test_zsh_hook.sh

# Python CLI / MCP / Worker（75 个测试）
cd python && uv run pytest -v

# 跨模块端到端集成测试
./scripts/e2e_test.sh
```
