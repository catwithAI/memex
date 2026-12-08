# memex (Python)

Python side of Memex: read-only access to the daemon-owned `raw.db`, the
derived `memory.db`, a cold-path digestion worker, a CLI, and a stdio MCP
server.

```bash
uv sync
uv run memex status
uv run memex-mcp        # stdio MCP server
uv run pytest -v
```

Runtime files live under `MEMEX_DATA_DIR` (default `~/.memex`).

- `raw.db` — append-only events / activity spans (written by `memex-daemon`).
- `memory.db` — sessions, memories, patterns, and worker cursors (written here).

## Digestion

```bash
uv run memex digest --dry-run   # preview chunks, write nothing
uv run memex digest             # persist sessions + daily patterns
```

The built-in heuristic summarizer needs no API key. To use any
OpenAI-compatible chat endpoint, set `MEMEX_LLM_API_KEY`,
`MEMEX_LLM_BASE_URL`, and `MEMEX_LLM_MODEL` (optionally force a mode with
`MEMEX_SUMMARIZER=heuristic|openai|auto`). Failed LLM calls fall back to the
heuristic summarizer.