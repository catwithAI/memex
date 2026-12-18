"""Cold-path digestion: raw events -> sessions + daily behavior patterns.

Phase 3 ready: the pipeline is summarizer-agnostic.  A heuristic summarizer is
built in so the worker is immediately runnable/testable without any API key;
an OpenAI-compatible HTTP summarizer is selected automatically from
``MEMEX_LLM_*`` environment variables and falls back to the heuristic one on
failure.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import warnings
import webbrowser
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Literal, Mapping, Protocol, Sequence

try:  # pragma: no cover - POSIX-only (macOS/Linux) in practice
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

from .compaction import CompactedChunk, CompactionConfig, Compactor
from .config import (
    ContextConfig,
    DailyReportConfig,
    DigestionConfig,
    VisualCaptureSettings,
    load_config,
    load_context_config,
    load_daily_report_config,
    load_digestion_config,
    load_llm_config,
    load_user_config,
    load_visual_capture_config,
)
from .llm import LLMResponse, ModelRouter
from .memory_store import MemoryStore
from .privacy import PrivacyConfig, PrivacyFilter
from .raw_store import RawStore
from .report import write_daily_report
from .util import now_ms, parse_json_object

DEFAULT_CURSOR_NAME = "events"
DEFAULT_L2_CURSOR_NAME = "l2_sessions"
DAILY_PATTERN_TYPE = "daily_activity"
DAILY_DIGEST_PATTERN_TYPE = "daily_digest"
DEFAULT_CHUNK_GAP_MS = 20 * 60 * 1000  # 20 minutes
DEFAULT_PROJECT_SWITCH_GAP_MS = 5 * 60 * 1000  # 5 minutes
DEFAULT_MAX_CHUNK_MS = 90 * 60 * 1000  # 90 minutes
DEFAULT_SETTLE_MINUTES = 10
DEFAULT_SCAN_LIMIT = 500
DEFAULT_L2_LIMIT = 50
DEFAULT_ACTIVE_MEMORY_LIMIT = 150
MAX_REFLECTION_EVIDENCE_ITEMS = 35
MAX_REFLECTION_EVIDENCE_CHARS = 6500
MS_PER_DAY = 24 * 60 * 60 * 1000

_SHELL_PREFIXES = (
    "docker ",
    "kubectl ",
    "grep ",
    "git ",
    "ssh ",
    "curl ",
    "wget ",
    "cat ",
    "tail ",
    "head ",
    "ls ",
    "cd ",
    "sudo ",
    "vim ",
    "python ",
    "python3 ",
    "uv ",
    "npm ",
    "pnpm ",
    "root@",
    "export ",
)
_AI_CHAT_CONTEXT_HINTS = (
    "gemini.google.com",
    "chatgpt.com",
    "chat.openai.com",
    "claude.ai",
    "deepseek.com",
    "qianwen",
    "kimi",
    "perplexity.ai",
    "poe.com",
    "agent.",
    "feishu.cn",
    "larksuite.com",
)
DEFAULT_SPAN_LIMIT = 500
MAX_PROMPT_EVENTS = 120
LOCK_POLL_SEC = 0.05
LOCK_TIMEOUT_SEC = 2.0

ENV_LLM_API_KEY = "MEMEX_LLM_API_KEY"
ENV_LLM_BASE_URL = "MEMEX_LLM_BASE_URL"
ENV_LLM_MODEL = "MEMEX_LLM_MODEL"
ENV_SUMMARIZER = "MEMEX_SUMMARIZER"


# --------------------------------------------------------------------- models
@dataclass(slots=True)
class RawEvent:
    id: int
    ts: int
    source: str = ""
    event_type: str = ""
    app: str = ""
    context_key: str = ""
    text_content: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "RawEvent":
        payload = raw.get("payload")
        if not isinstance(payload, dict):
            payload = parse_json_object(raw.get("payload_json", "{}"))
        return cls(
            id=int(raw["id"]),
            ts=int(raw["ts"]),
            source=str(raw.get("source") or ""),
            event_type=str(raw.get("event_type") or ""),
            app=str(raw.get("app") or ""),
            context_key=str(raw.get("context_key") or ""),
            text_content=str(raw.get("text_content") or ""),
            payload=payload,
        )


@dataclass(slots=True)
class Chunk:
    """A coherent slice of activity (time gap and/or project switch)."""

    events: list[RawEvent]
    project: str = ""

    @property
    def start_ts(self) -> int:
        return self.events[0].ts

    @property
    def end_ts(self) -> int:
        return self.events[-1].ts

    @property
    def duration_sec(self) -> float:
        return max(0.0, (self.end_ts - self.start_ts) / 1000.0)

    @property
    def event_ids(self) -> list[int]:
        return [event.id for event in self.events]

    @property
    def sources(self) -> list[str]:
        return sorted({event.source for event in self.events if event.source})

    @property
    def apps(self) -> list[str]:
        return sorted({event.app for event in self.events if event.app})

    @property
    def contexts(self) -> list[str]:
        return sorted({event.context_key for event in self.events if event.context_key})


@dataclass(slots=True)
class ChunkSummary:
    title: str = ""
    summary: str = ""
    project: str = ""
    people: list[str] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "summary": self.summary,
            "project": self.project,
            "people": list(self.people),
            "decisions": list(self.decisions),
            "open_questions": list(self.open_questions),
        }


@dataclass(slots=True)
class DigestResult:
    dry_run: bool
    cursor_before: int
    cursor_after: int
    events_scanned: int
    chunks: int
    sessions_created: int
    patterns_written: int
    summaries: list[dict[str, Any]] = field(default_factory=list)
    patterns: list[dict[str, Any]] = field(default_factory=list)
    summarizer: str = ""
    # Phase 3 observability: settle window, empty-chunk skipping and compaction.
    unsettled_chunks: int = 0
    skipped_empty_chunks: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model_used: str = ""
    raw_chars: int = 0
    compacted_chars: int = 0
    compression_ratio: float = 0.0
    compaction: list[dict[str, Any]] = field(default_factory=list)
    status: str = "ok"
    error: str = ""

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def as_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "cursor_before": self.cursor_before,
            "cursor_after": self.cursor_after,
            "events_scanned": self.events_scanned,
            "chunks": self.chunks,
            "sessions_created": self.sessions_created,
            "patterns_written": self.patterns_written,
            "summarizer": self.summarizer,
            "summaries": self.summaries,
            "patterns": self.patterns,
            "unsettled_chunks": self.unsettled_chunks,
            "skipped_empty_chunks": self.skipped_empty_chunks,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "model_used": self.model_used,
            "raw_chars": self.raw_chars,
            "compacted_chars": self.compacted_chars,
            "compression_ratio": self.compression_ratio,
            "compaction": self.compaction,
            "status": self.status,
            "error": self.error,
        }


@dataclass(slots=True)
class ConsolidationResult:
    """Outcome of one L2 consolidation pass."""

    dry_run: bool
    cursor_before: int
    cursor_after: int
    sessions_processed: int = 0
    memories_added: int = 0
    memories_updated: int = 0
    memories_deprecated: int = 0
    memories_skipped: int = 0
    patterns_written: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model_used: str = ""
    status: str = "ok"
    error: str = ""
    memory_operations: list[dict[str, Any]] = field(default_factory=list)
    daily_digest: dict[str, Any] = field(default_factory=dict)
    report_path: str = ""
    raw_pruned: dict[str, int] = field(default_factory=dict)

    @property
    def operations(self) -> list[dict[str, Any]]:
        """Alias for :attr:`memory_operations`."""
        return self.memory_operations

    @property
    def digest(self) -> dict[str, Any]:
        """Alias for :attr:`daily_digest`."""
        return self.daily_digest

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def as_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "cursor_before": self.cursor_before,
            "cursor_after": self.cursor_after,
            "sessions_processed": self.sessions_processed,
            "memories_added": self.memories_added,
            "memories_updated": self.memories_updated,
            "memories_deprecated": self.memories_deprecated,
            "memories_skipped": self.memories_skipped,
            "patterns_written": self.patterns_written,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "model_used": self.model_used,
            "status": self.status,
            "error": self.error,
            "memory_operations": self.memory_operations,
            "daily_digest": self.daily_digest,
            "report_path": self.report_path,
            "raw_pruned": self.raw_pruned,
        }


class Summarizer(Protocol):
    """Pluggable session summarizer (heuristic, local, or cloud LLM)."""

    def summarize(self, chunk: Chunk) -> ChunkSummary:  # pragma: no cover - protocol
        ...


# ------------------------------------------------------------------ chunking
def project_for_event(event: RawEvent) -> str:
    """Best-effort project key for grouping events into sessions."""
    payload = event.payload
    for key in ("git_repo", "project", "repo"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if event.source == "terminal" and event.context_key:
        return event.context_key
    return ""


def group_events(
    events: Iterable[RawEvent | Mapping[str, Any]],
    gap_ms: int = DEFAULT_CHUNK_GAP_MS,
    project_switch_gap_ms: int = DEFAULT_PROJECT_SWITCH_GAP_MS,
    max_chunk_ms: int = DEFAULT_MAX_CHUNK_MS,
) -> list[Chunk]:
    """Split events into time/project chunks.

    A new chunk starts when the gap since the previous event exceeds ``gap_ms``
    or when the project changes after at least ``project_switch_gap_ms`` of
    separation.  This keeps an interleaved quick tab-switch from shattering a
    single working session.

    ``max_chunk_ms`` is a soft cap: a long run of closely spaced events is
    split into sub-chunks whose span does not exceed the cap (default 90
    minutes).  Pass ``0`` (or a non-positive value) to disable the cap.
    """
    chunks: list[Chunk] = []
    current: Chunk | None = None

    for item in events:
        event = item if isinstance(item, RawEvent) else RawEvent.from_mapping(item)
        event_project = project_for_event(event)
        if current is None:
            current = Chunk(events=[event], project=event_project)
            continue

        gap = event.ts - current.events[-1].ts
        project_switch = (
            bool(event_project)
            and bool(current.project)
            and event_project != current.project
            and gap >= project_switch_gap_ms
        )
        if gap > gap_ms or project_switch:
            chunks.append(current)
            current = Chunk(events=[event], project=event_project)
        else:
            current.events.append(event)
            if not current.project and event_project:
                current.project = event_project

    if current is not None:
        chunks.append(current)
    return _soft_split_chunks(chunks, max_chunk_ms)


def _soft_split_chunks(chunks: Iterable[Chunk], max_chunk_ms: int) -> list[Chunk]:
    """Split chunks whose wall-clock span exceeds ``max_chunk_ms``."""
    limit = int(max_chunk_ms or 0)
    if limit <= 0:
        return list(chunks)

    result: list[Chunk] = []
    for chunk in chunks:
        current: list[RawEvent] = []
        for event in chunk.events:
            if not current:
                current.append(event)
                continue
            if event.ts - current[0].ts > limit:
                result.append(Chunk(events=current, project=chunk.project))
                current = [event]
            else:
                current.append(event)
        if current:
            result.append(Chunk(events=current, project=chunk.project))
    return result


# ---------------------------------------------------------------- heuristic
_DECISION_RE = re.compile(
    r"\b(decided|decision|agreed|we will|we'll|plan to|going to)\b"
    r"|决定|结论|方案|计划",
    re.IGNORECASE,
)


def _top_counter(counter: Counter[str], n: int = 3) -> str:
    return ", ".join(f"{key} ({count})" for key, count in counter.most_common(n))


def _format_clock(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000).strftime("%H:%M")


def _iter_people(payload: Mapping[str, Any]) -> Iterable[str]:
    for key in ("people", "participants", "attendees", "speakers"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            yield value.strip()
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, str) and item.strip():
                    yield item.strip()


class HeuristicSummarizer:
    """Deterministic, API-free summarizer that still extracts useful signal."""

    name = "heuristic"

    def summarize(self, chunk: Chunk) -> ChunkSummary:
        events = chunk.events
        apps: Counter[str] = Counter()
        contexts: Counter[str] = Counter()
        commands: Counter[str] = Counter()
        domains: Counter[str] = Counter()
        people: list[str] = []
        decisions: list[str] = []
        open_questions: list[str] = []
        notes: list[str] = []

        for event in events:
            if event.app:
                apps[event.app] += 1
            if event.context_key:
                contexts[event.context_key] += 1

            if event.source == "terminal":
                command = str(event.payload.get("command") or "").strip()
                if command:
                    commands[command] += 1
                if command and len(notes) < 3:
                    notes.append(f"$ {command}")
            elif event.source == "browser":
                domain = str(event.payload.get("domain") or event.context_key or "").strip()
                if domain:
                    domains[domain] += 1
                title = str(event.payload.get("title") or "").strip()
                if title and len(notes) < 3:
                    notes.append(title)
            elif event.source == "clipboard" and len(notes) < 3:
                text = event.text_content.strip()
                if text:
                    notes.append(f"copied: {text[:160]}")

            for person in _iter_people(event.payload):
                if person not in people:
                    people.append(person)

            for line in event.text_content.splitlines():
                line = line.strip()
                if not line:
                    continue
                if _DECISION_RE.search(line) and len(decisions) < 5:
                    if line not in decisions:
                        decisions.append(line[:240])
                if (line.endswith("?") or line.endswith("？")) and len(open_questions) < 5:
                    if line not in open_questions:
                        open_questions.append(line[:240])

        focus = chunk.project or (contexts.most_common(1)[0][0] if contexts else "")
        if not focus:
            focus = apps.most_common(1)[0][0] if apps else "activity"
        title = f"{focus}: {_format_clock(chunk.start_ts)}–{_format_clock(chunk.end_ts)}"

        minutes = max(0, round(chunk.duration_sec / 60))
        lines = [
            f"Activity from {_format_clock(chunk.start_ts)} to "
            f"{_format_clock(chunk.end_ts)} ({minutes} min, {len(events)} events)."
        ]
        if apps:
            lines.append(f"Top apps: {_top_counter(apps)}.")
        if contexts:
            lines.append(f"Contexts: {_top_counter(contexts)}.")
        if commands:
            lines.append(f"Commands: {_top_counter(commands)}.")
        if domains:
            lines.append(f"Sites: {_top_counter(domains)}.")
        if notes:
            lines.append("Highlights: " + " | ".join(notes[:3]))
        if decisions:
            lines.append("Decisions: " + " | ".join(decisions[:3]))
        if open_questions:
            lines.append("Open questions: " + " | ".join(open_questions[:3]))

        return ChunkSummary(
            title=title[:300],
            summary="\n".join(lines),
            project=chunk.project,
            people=people[:10],
            decisions=decisions,
            open_questions=open_questions,
        )


# ------------------------------------------------------- OpenAI-compatible
def _chat_completions_url(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _event_prompt_lines(chunk: Chunk) -> list[str]:
    lines: list[str] = []
    for event in chunk.events[-MAX_PROMPT_EVENTS:]:
        text = " ".join(event.text_content.split())[:300]
        payload_bits = []
        for key in ("command", "url", "title", "cwd", "domain"):
            value = event.payload.get(key)
            if isinstance(value, str) and value:
                payload_bits.append(f"{key}={value[:160]}")
        detail = " ".join(payload_bits)
        lines.append(
            f"[{_format_clock(event.ts)}] {event.source}/{event.event_type} "
            f"app={event.app} ctx={event.context_key} text={text} {detail}".strip()
        )
    return lines


class OpenAICompatSummarizer:
    """Summarizer for any OpenAI-compatible ``/chat/completions`` endpoint."""

    name = "openai"

    SYSTEM_PROMPT = (
        "You are Memex, a personal activity memory engine. Summarize the user's "
        "activity chunk into JSON with keys: title, summary, project, people, "
        "decisions, open_questions. Be concrete, preserve project names, commands, "
        "domains, decisions and unresolved questions. Return JSON only."
    )

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        timeout: float = 60.0,
        fallback: Summarizer | None = None,
    ) -> None:
        if not api_key or not base_url or not model:
            raise ValueError("api_key, base_url and model are required")
        self.api_key = api_key
        self.base_url = base_url
        self.model = model
        self.timeout = timeout
        self.fallback = fallback

    def _request_payload(self, chunk: Chunk) -> dict[str, Any]:
        prompt = "\n".join(_event_prompt_lines(chunk))
        user_content = (
            f"Project hint: {chunk.project or 'unknown'}\n"
            f"Start: {datetime.fromtimestamp(chunk.start_ts / 1000).isoformat()}\n"
            f"End: {datetime.fromtimestamp(chunk.end_ts / 1000).isoformat()}\n\n"
            f"Events:\n{prompt}"
        )
        return {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": self.SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
        }

    def summarize(self, chunk: Chunk) -> ChunkSummary:
        try:
            data = json.dumps(self._request_payload(chunk)).encode("utf-8")
            request = urllib.request.Request(
                _chat_completions_url(self.base_url),
                data=data,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
            content = body["choices"][0]["message"]["content"]
            return self._parse_content(content, chunk)
        except Exception as exc:  # network, auth, schema, parse...
            if self.fallback is not None:
                warnings.warn(f"OpenAI summarizer failed ({exc}); using heuristic fallback")
                return self.fallback.summarize(chunk)
            raise

    @staticmethod
    def _parse_content(content: str, chunk: Chunk) -> ChunkSummary:
        text = content.strip()
        if text.startswith("```"):
            text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
            text = re.sub(r"\n?```$", "", text)
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("summarizer did not return a JSON object")

        def _list(value: Any) -> list[str]:
            if isinstance(value, str):
                return [value] if value.strip() else []
            if isinstance(value, (list, tuple)):
                return [str(item) for item in value if str(item).strip()]
            return []

        return ChunkSummary(
            title=str(parsed.get("title") or ""),
            summary=str(parsed.get("summary") or ""),
            project=str(parsed.get("project") or chunk.project),
            people=_list(parsed.get("people")),
            decisions=_list(parsed.get("decisions")),
            open_questions=_list(parsed.get("open_questions")),
        )


def build_summarizer(env: Mapping[str, str] | None = None) -> Summarizer:
    """Select a summarizer from ``MEMEX_SUMMARIZER`` / ``MEMEX_LLM_*``."""
    env = os.environ if env is None else env
    mode = (env.get(ENV_SUMMARIZER) or "auto").strip().lower()
    api_key = (env.get(ENV_LLM_API_KEY) or "").strip()
    base_url = (env.get(ENV_LLM_BASE_URL) or "").strip()
    model = (env.get(ENV_LLM_MODEL) or "").strip()
    configured = bool(api_key and base_url and model)

    if mode == "heuristic":
        return HeuristicSummarizer()
    if mode == "openai" and not configured:
        raise ValueError(
            f"MEMEX_SUMMARIZER=openai requires {ENV_LLM_API_KEY}, "
            f"{ENV_LLM_BASE_URL} and {ENV_LLM_MODEL}"
        )
    if configured:
        return OpenAICompatSummarizer(
            api_key=api_key,
            base_url=base_url,
            model=model,
            fallback=HeuristicSummarizer(),
        )
    return HeuristicSummarizer()


# ----------------------------------------------------------------- routing
def _string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    return []


def _chunk_summary_from_mapping(
    parsed: Mapping[str, Any], chunk: Chunk, project: str = ""
) -> ChunkSummary:
    """Build a :class:`ChunkSummary` from a model JSON object."""
    raw_project = parsed.get("project")
    if isinstance(raw_project, (list, tuple)):
        resolved_project = ", ".join(str(item).strip() for item in raw_project if str(item).strip())
    else:
        resolved_project = str(raw_project or "").strip()
    return ChunkSummary(
        title=str(parsed.get("title") or ""),
        summary=str(parsed.get("summary") or ""),
        project=resolved_project or project or chunk.project,
        people=_string_list(parsed.get("people")),
        decisions=_string_list(parsed.get("decisions")),
        open_questions=_string_list(parsed.get("open_questions")),
    )


def _raw_event_dict(event: RawEvent) -> dict[str, Any]:
    """Serialize a :class:`RawEvent` into the mapping the compactor expects."""
    return {
        "id": event.id,
        "ts": event.ts,
        "source": event.source,
        "event_type": event.event_type,
        "app": event.app,
        "context_key": event.context_key,
        "text_content": event.text_content,
        "payload": dict(event.payload),
    }


class RouterSummarizer:
    """Summarizer backed by :class:`~memex.llm.ModelRouter`.

    Multi-profile fallback, retries and JSON parsing live in the router; on
    failure the worker (or this class) falls back to the heuristic summarizer.
    The preferred entry point is :meth:`summarize_compacted`, which sends the
    already privacy-redacted and token-budgeted ``CompactedChunk.prompt_text``.
    """

    name = "router"

    SYSTEM_PROMPT = (
        "You are Memex, a personal activity memory engine. Summarize one "
        "compacted activity chunk into concise structured JSON with keys: "
        "title, summary, project, people, decisions, open_questions.\n"
        "Focus strictly on what the USER actively worked on or personally "
        "participated in (coding, terminal commands, debugging, writing, "
        "configuring, billing/admin tasks, or direct messages they actively "
        "replied to).\n"
        "Important filtering rules:\n"
        "1. IM / group-chat Screen OCR is often passive read-only viewing: "
        "if the user merely glanced at a group chat without speaking, being "
        "addressed, or following up in terminal/editor, IGNORE those other "
        "people's discussions completely — do NOT include them in title, "
        "summary, project, people, decisions, or open_questions.\n"
        "2. Distinguish meta-work (developing, debugging, or evaluating an "
        "AI agent, miniapp, or benchmark suite) from sample/test-case content "
        "displayed inside a test or Agent UI (such as standardized prompts "
        "reading inputs/... and writing output/..., fictional company names, "
        "or mock business tasks like contract review, shift scheduling, PPT "
        "generation, retail analytics, or standalone coding puzzles). When "
        "activity occurs on configured test/evaluation hosts or alongside "
        "eval/benchmark development, summarize it as running/inspecting "
        "evaluation or test cases under the real engineering project — NEVER "
        "treat those mock test-case scenarios as the user's real business "
        "tasks, decisions, or open questions.\n"
        "3. Routine low-signal browsing (reading tech news, Bing daily quiz/"
        "rewards, casual scrolling) should be omitted or mentioned in at most "
        "a few words — never treat them as main work.\n"
        "4. Keep summary scannable: one short sentence per distinct task. "
        "Preserve the user's language (Chinese or English) exactly as seen. "
        "Return JSON only."
    )

    def __init__(
        self,
        router: ModelRouter,
        fallback: Summarizer | None = None,
        tier: Literal["l1", "l2"] = "l1",
        context_config: ContextConfig | None = None,
    ) -> None:
        self.router = router
        self.fallback = fallback if fallback is not None else HeuristicSummarizer()
        self.tier = tier
        self.context_config = context_config or ContextConfig()

    # ------------------------------------------------------------- prompts
    @staticmethod
    def _time_label(ts_ms: int) -> str:
        return datetime.fromtimestamp(ts_ms / 1000).isoformat()

    def _compacted_prompt(self, compacted: CompactedChunk, chunk: Chunk) -> str:
        body = compacted.prompt_text.strip()
        if not body:
            body = "\n".join(_event_prompt_lines(chunk))
        project = compacted.project or chunk.project or "unknown"
        context_block = self.context_config.format_prompt_block()
        prefix = f"{context_block}\n\n" if context_block else ""
        return (
            f"{prefix}"
            f"Project hint: {project}\n"
            f"Start: {self._time_label(compacted.start_ts or chunk.start_ts)}\n"
            f"End: {self._time_label(compacted.end_ts or chunk.end_ts)}\n\n"
            f"Compacted activity:\n{body}"
        )

    # -------------------------------------------------------------- public
    def summarize_compacted(
        self,
        compacted: CompactedChunk,
        chunk: Chunk,
        profile_override: str | None = None,
    ) -> tuple[ChunkSummary, LLMResponse]:
        response = self.router.complete_json(
            tier=self.tier,
            system_prompt=self.SYSTEM_PROMPT,
            user_prompt=self._compacted_prompt(compacted, chunk),
            profile_override=profile_override,
        )
        project = compacted.project or chunk.project
        return _chunk_summary_from_mapping(response.parsed_json, chunk, project), response

    def summarize(self, chunk: Chunk) -> ChunkSummary:  # pragma: no cover - legacy path
        """Protocol-compatible summary from raw events (no compaction)."""
        user_prompt = (
            f"Project hint: {chunk.project or 'unknown'}\n"
            f"Events:\n" + "\n".join(_event_prompt_lines(chunk))
        )
        try:
            response = self.router.complete_json(
                tier=self.tier,
                system_prompt=self.SYSTEM_PROMPT,
                user_prompt=user_prompt,
            )
            return _chunk_summary_from_mapping(response.parsed_json, chunk)
        except Exception as exc:
            warnings.warn(f"router summarizer failed ({exc}); using heuristic fallback")
            return self.fallback.summarize(chunk)


# ------------------------------------------------------------------- worker
def _day_start(ts_ms: int) -> int:
    day = 24 * 60 * 60 * 1000
    return int(ts_ms) - (int(ts_ms) % day)


def _day_label(day_start_ts: int) -> str:
    return datetime.fromtimestamp(day_start_ts / 1000, tz=timezone.utc).date().isoformat()


def _runtime_dir(config: Any, memory_store: MemoryStore | None) -> Path:
    """Directory for lock files.

    An explicitly configured ``MEMEX_DATA_DIR`` always wins (that is the
    canonical ``<data_dir>``); otherwise, when stores are injected (tests,
    library use), the owning ``memory.db`` folder keeps locks isolated.
    """
    if (os.environ.get("MEMEX_DATA_DIR") or "").strip():
        return Path(config.data_dir)
    db_path = getattr(memory_store, "db_path", None)
    if db_path is not None:
        text = str(db_path)
        if text and text != ":memory:":
            return Path(db_path).parent
    return Path(config.data_dir)


@contextmanager
def _digest_lock(
    runtime_dir: Path,
    name: str,
    enabled: bool = True,
    timeout: float = LOCK_TIMEOUT_SEC,
) -> Iterator[bool]:
    """Best-effort non-blocking file lock guarding one digest tier.

    Yields ``True`` when the lock was acquired (or locking is disabled) and
    ``False`` when another process holds it.  Uses ``fcntl.flock`` so the
    hourly LaunchAgent and a manual run never overlap.
    """
    if not enabled or fcntl is None:
        yield True
        return

    fd: int | None = None
    try:
        runtime_dir.mkdir(parents=True, exist_ok=True)
        path = runtime_dir / f"{name}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(LOCK_POLL_SEC)
        yield True
    finally:
        if fd is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:  # pragma: no cover - defensive
                pass
            try:
                os.close(fd)
            except OSError:  # pragma: no cover - defensive
                pass


def _aggregate_compression(raw_chars: int, compacted_chars: int) -> float:
    if raw_chars <= 0:
        return 0.0
    return round(max(0.0, min(1.0, 1.0 - compacted_chars / raw_chars)), 4)


def _router_has_profiles(router: Any, tier: Literal["l1", "l2", "vlm"]) -> bool:
    """Return whether *router* exposes usable profiles for *tier*.

    Real :class:`ModelRouter` instances answer precisely; minimal injected
    routers without ``available_profiles`` are assumed usable so tests and
    library callers can stub just ``complete_json``.
    """
    checker = getattr(router, "available_profiles", None)
    if not callable(checker):
        return True
    try:
        return bool(checker(tier))
    except Exception:  # pragma: no cover - defensive
        return True


class DigestWorker:
    """Cursor-driven digestion of new raw events into ``memory.db``."""

    def __init__(
        self,
        raw_store: RawStore | None = None,
        memory_store: MemoryStore | None = None,
        summarizer: Summarizer | None = None,
        cursor_name: str = DEFAULT_CURSOR_NAME,
        chunk_gap_ms: int = DEFAULT_CHUNK_GAP_MS,
        project_switch_gap_ms: int = DEFAULT_PROJECT_SWITCH_GAP_MS,
        compactor: Compactor | None = None,
        router: ModelRouter | None = None,
        privacy_filter: PrivacyFilter | None = None,
        digestion_config: DigestionConfig | None = None,
        context_config: ContextConfig | None = None,
        visual_capture_config: VisualCaptureSettings | None = None,
        lock_timeout: float = LOCK_TIMEOUT_SEC,
    ) -> None:
        config = load_config()
        self.config = config
        self.raw = raw_store or RawStore(config.raw_db_path)
        self.memory = memory_store or MemoryStore(config.memory_db_path)
        self.runtime_dir = _runtime_dir(config, self.memory)
        self.user_config = load_user_config(config.config_path)
        self.digestion = digestion_config or load_digestion_config(self.user_config)
        self.context_config = (
            context_config
            if context_config is not None
            else load_context_config(self.user_config)
        )
        self.visual_capture = (
            visual_capture_config
            if visual_capture_config is not None
            else load_visual_capture_config(self.user_config)
        )
        self.privacy = privacy_filter or PrivacyFilter(
            PrivacyConfig.from_dict(self.user_config.get("privacy"))
        )

        if compactor is not None:
            self.compactor = compactor
        else:
            raw_compaction = self.user_config.get("compaction")
            compaction_data = (
                dict(raw_compaction) if isinstance(raw_compaction, Mapping) else {}
            )
            compaction_data.setdefault("max_token_budget", self.digestion.max_token_budget)
            if self.context_config.test_hosts and "test_hosts" not in compaction_data:
                compaction_data["test_hosts"] = list(self.context_config.test_hosts)
            self.compactor = Compactor(
                self.privacy, CompactionConfig.from_dict(compaction_data)
            )

        self.fallback = HeuristicSummarizer()
        llm_config = load_llm_config(self.user_config)
        self.router = router if router is not None else ModelRouter(llm_config)

        if summarizer is not None:
            self.summarizer = summarizer
        elif (os.environ.get(ENV_SUMMARIZER) or "").strip().lower() == "heuristic":
            self.summarizer = HeuristicSummarizer()
        elif self.router is not None and _router_has_profiles(self.router, "l1"):
            self.summarizer = RouterSummarizer(
                self.router,
                fallback=self.fallback,
                context_config=self.context_config,
            )
        else:
            self.summarizer = build_summarizer()

        self.cursor_name = cursor_name
        self.chunk_gap_ms = chunk_gap_ms
        self.project_switch_gap_ms = project_switch_gap_ms
        self.max_chunk_ms = max(0, int(self.digestion.max_chunk_minutes)) * 60 * 1000
        self.lock_timeout = max(0.0, float(lock_timeout))

    @property
    def _summarizer_name(self) -> str:
        return getattr(self.summarizer, "name", type(self.summarizer).__name__)

    # ------------------------------------------------------------------ run
    def run(
        self,
        dry_run: bool = False,
        limit: int = DEFAULT_SCAN_LIMIT,
        max_chunks: int | None = None,
        settle_minutes: int | None = None,
        profile_override: str | None = None,
        now_ts: int | None = None,
    ) -> DigestResult:
        started_ts = now_ms()
        cursor_before = self.memory.get_cursor(self.cursor_name)

        with _digest_lock(
            self.runtime_dir,
            "digest_l1",
            enabled=not dry_run,
            timeout=self.lock_timeout,
        ) as acquired:
            if not acquired:
                result = DigestResult(
                    dry_run=dry_run,
                    cursor_before=cursor_before,
                    cursor_after=cursor_before,
                    events_scanned=0,
                    chunks=0,
                    sessions_created=0,
                    patterns_written=0,
                    summarizer=self._summarizer_name,
                    status="locked",
                    error="another L1 digest is already running",
                )
                if not dry_run:
                    self._record_run(started_ts, result)
                return result

            raw_events = self.raw.get_events_after(cursor_before, limit=limit)
            if not raw_events:
                result = DigestResult(
                    dry_run=dry_run,
                    cursor_before=cursor_before,
                    cursor_after=cursor_before,
                    events_scanned=0,
                    chunks=0,
                    sessions_created=0,
                    patterns_written=0,
                    summarizer=self._summarizer_name,
                )
                if not dry_run:
                    self._record_run(started_ts, result)
                return result

            chunks = group_events(
                raw_events,
                self.chunk_gap_ms,
                self.project_switch_gap_ms,
                self.max_chunk_ms,
            )

            settle = (
                self.digestion.settle_minutes
                if settle_minutes is None
                else max(0, int(settle_minutes))
            )
            current_ts = now_ms() if now_ts is None else int(now_ts)
            settle_cutoff = current_ts - settle * 60_000

            settled: list[Chunk] = []
            unsettled_chunks = 0
            for chunk in chunks:
                if unsettled_chunks or chunk.end_ts > settle_cutoff:
                    unsettled_chunks += 1
                    continue
                settled.append(chunk)

            if max_chunks is not None:
                settled = settled[: max(0, int(max_chunks))]

            result = self._process_chunks(
                dry_run=dry_run,
                raw_events=raw_events,
                settled=settled,
                unsettled_chunks=unsettled_chunks,
                profile_override=profile_override,
            )
            if not dry_run:
                self._record_run(started_ts, result)
            return result

    # ------------------------------------------------------------- pipeline
    def _process_chunks(
        self,
        *,
        dry_run: bool,
        raw_events: Sequence[Mapping[str, Any]],
        settled: Sequence[Chunk],
        unsettled_chunks: int,
        profile_override: str | None,
    ) -> DigestResult:
        cursor_before = self.memory.get_cursor(self.cursor_name)

        summaries: list[ChunkSummary] = []
        completed_chunks: list[Chunk] = []
        sessions_created = 0
        skipped_empty_chunks = 0
        prompt_tokens = 0
        completion_tokens = 0
        raw_chars = 0
        compacted_chars = 0
        models: list[str] = []
        compaction: list[dict[str, Any]] = []
        status = "ok"
        error = ""

        for chunk in settled:
            compacted = self._compact(chunk)
            vlm_summary, vlm_response = self._enrich_with_vlm(chunk, dry_run=dry_run)
            if vlm_summary:
                vlm_block = f"\n\n## Visual Timeline (VLM)\n{vlm_summary}"
                compacted.prompt_text = (compacted.prompt_text + vlm_block).strip()
                compacted.has_signal = True
            if vlm_response is not None:
                prompt_tokens += int(vlm_response.usage.prompt_tokens)
                completion_tokens += int(vlm_response.usage.completion_tokens)
                if vlm_response.model:
                    models.append(vlm_response.model)

            stats = compacted.stats
            raw_chars += int(stats.raw_chars)
            compacted_chars += int(stats.compacted_chars)
            compaction.append(
                {
                    "start_ts": chunk.start_ts,
                    "end_ts": chunk.end_ts,
                    "project": compacted.project or chunk.project,
                    "has_signal": compacted.has_signal,
                    "stats": stats.to_dict(),
                    "prompt_preview": compacted.prompt_text[:1200],
                }
            )

            if not compacted.has_signal:
                # Pure noise: never spend tokens, but consume the events.
                skipped_empty_chunks += 1
                completed_chunks.append(chunk)
                continue

            try:
                summary, response = self._summarize(
                    chunk, compacted=compacted, profile_override=profile_override
                )
            except Exception as exc:
                # When L1 is backed by an LLM router, do not silently degrade
                # to heuristic summaries and advance the cursor; keep the
                # failed chunk (and later chunks) unconsumed so the next run
                # retries once the LLM/network recovers.
                status = "error"
                error = str(exc) or exc.__class__.__name__
                break

            summaries.append(summary)
            if response is not None:
                prompt_tokens += int(response.usage.prompt_tokens)
                completion_tokens += int(response.usage.completion_tokens)
                if response.model:
                    models.append(response.model)

            completed_chunks.append(chunk)
            if dry_run:
                continue
            self.memory.insert_session(
                start_ts=chunk.start_ts,
                end_ts=chunk.end_ts,
                title=summary.title,
                summary=summary.summary,
                project=summary.project or compacted.project or chunk.project,
                people=summary.people,
                decisions=summary.decisions,
                open_questions=summary.open_questions,
                source_event_ids=chunk.event_ids,
                created_ts=now_ms(),
            )
            sessions_created += 1

        processed_events = [event for chunk in completed_chunks for event in chunk.events]
        patterns = self._build_patterns(processed_events, completed_chunks)
        patterns_written = 0
        if not dry_run:
            for pattern in patterns:
                self.memory.replace_pattern(
                    period_start_ts=pattern["period_start_ts"],
                    period_end_ts=pattern["period_end_ts"],
                    pattern_type=DAILY_PATTERN_TYPE,
                    label=pattern["label"],
                    metrics=pattern["metrics"],
                )
                patterns_written += 1
            if processed_events:
                # Only ever advance over chunks we fully processed; held-back
                # (unsettled) or failed chunks stay for the next run.
                self.memory.set_cursor(self.cursor_name, processed_events[-1].id)

        cursor_after = (
            processed_events[-1].id if (not dry_run and processed_events) else cursor_before
        )
        return DigestResult(
            dry_run=dry_run,
            cursor_before=cursor_before,
            cursor_after=cursor_after,
            events_scanned=len(raw_events),
            chunks=len(settled),
            sessions_created=sessions_created,
            patterns_written=patterns_written,
            summaries=[summary.to_dict() for summary in summaries],
            patterns=patterns,
            summarizer=self._summarizer_name,
            unsettled_chunks=unsettled_chunks,
            skipped_empty_chunks=skipped_empty_chunks,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model_used=", ".join(dict.fromkeys(models)),
            raw_chars=raw_chars,
            compacted_chars=compacted_chars,
            compression_ratio=_aggregate_compression(raw_chars, compacted_chars),
            compaction=compaction,
            status=status,
            error=error,
        )

    # ------------------------------------------------------------ internals
    def _compact(self, chunk: Chunk) -> CompactedChunk:
        events = [_raw_event_dict(event) for event in chunk.events]
        spans = self._spans_for(chunk.start_ts, chunk.end_ts)
        try:
            return self.compactor.compact_chunk(events, spans, project=chunk.project)
        except Exception as exc:  # pragma: no cover - defensive
            warnings.warn(f"compaction failed ({exc}); falling back to raw prompt")
            return CompactedChunk(
                start_ts=chunk.start_ts,
                end_ts=chunk.end_ts,
                project=chunk.project,
                prompt_text="\n".join(_event_prompt_lines(chunk)),
                source_event_ids=chunk.event_ids,
                has_signal=bool(chunk.events),
            )

    def _spans_for(self, start_ts: int, end_ts: int) -> list[dict[str, Any]]:
        """Fetch activity spans overlapping the chunk window."""
        get_spans = getattr(self.raw, "get_spans", None)
        if callable(get_spans):
            try:
                return list(get_spans(start_ts, end_ts))
            except TypeError:
                try:
                    return list(get_spans(start_ts=start_ts, end_ts=end_ts))
                except Exception:  # pragma: no cover - defensive
                    return []
            except Exception:  # pragma: no cover - defensive
                return []
        try:
            timeline = self.raw.get_timeline(start_ts, end_ts, limit=DEFAULT_SPAN_LIMIT)
        except Exception:  # pragma: no cover - defensive
            return []
        if isinstance(timeline, Mapping):
            return list(timeline.get("spans") or [])
        return list(timeline or [])

    VLM_SYSTEM_PROMPT = (
        "You are a concise desktop activity visual analyzer (Dayflow-style). "
        "Given chronological screenshots from one work session, return JSON: "
        '{"visual_summary": "2-4 short sentences describing what the user '
        'was actually accomplishing across apps/windows"}. '
        "Distinguish real engineering/writing work from mock test cases or "
        "benchmark prompts displayed inside a test/Agent UI. Preserve the "
        "user's language (Chinese or English). Return JSON only."
    )

    def _enrich_with_vlm(
        self, chunk: Chunk, *, dry_run: bool
    ) -> tuple[str, LLMResponse | None]:
        """Consume ``pending_vlm`` keyframes for *chunk* in ``vlm``/``hybrid`` mode."""
        if not self.visual_capture.uses_vlm or self.router is None:
            return "", None
        if not _router_has_profiles(self.router, "vlm"):
            return "", None
        getter = getattr(self.raw, "get_pending_vlm_frames", None)
        if not callable(getter):
            return "", None
        frames = getter(chunk.start_ts, chunk.end_ts, limit=32)
        if not frames:
            return "", None

        readable = [
            frame
            for frame in frames
            if frame.get("file_path") and Path(frame["file_path"]).is_file()
        ]
        if not readable:
            return "", None

        max_frames = max(1, int(self.visual_capture.vlm_max_frames_per_chunk))
        if len(readable) > max_frames:
            step = (len(readable) - 1) / max(1, max_frames - 1)
            indices = sorted({round(i * step) for i in range(max_frames)})
            sampled = [readable[idx] for idx in indices]
        else:
            sampled = readable

        context_block = self.context_config.format_prompt_block()
        frame_lines = [
            f"- {_format_local_time(f['ts'])} | {f.get('app', '')} | {f.get('window_title', '')}"
            for f in sampled
        ]
        user_prompt = (
            (f"{context_block}\n\n" if context_block else "")
            + "Chronological screenshots in this session:\n"
            + "\n".join(frame_lines)
        )
        try:
            response = self.router.complete_vision_json(
                tier="vlm",
                system_prompt=self.VLM_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                image_paths=[f["file_path"] for f in sampled],
            )
        except Exception as exc:
            warnings.warn(f"VLM visual summary failed ({exc}); continuing without VLM")
            return "", None

        summary = str(response.parsed_json.get("visual_summary") or "").strip()
        if not dry_run:
            marker = getattr(self.raw, "mark_vlm_frames_done", None)
            if callable(marker):
                marker(
                    [f["id"] for f in frames],
                    summary=summary,
                    delete_files=self.visual_capture.vlm_delete_after_digest,
                )
        return summary, response

    def _summarize(
        self,
        chunk: Chunk,
        compacted: CompactedChunk | None = None,
        profile_override: str | None = None,
    ) -> tuple[ChunkSummary, LLMResponse | None]:
        if isinstance(self.summarizer, RouterSummarizer):
            if compacted is None:
                compacted = self._compact(chunk)
            return self.summarizer.summarize_compacted(
                compacted, chunk, profile_override
            )

        try:
            return self.summarizer.summarize(chunk), None
        except Exception as exc:
            warnings.warn(f"summarizer failed ({exc}); using heuristic fallback")
            return self.fallback.summarize(chunk), None

    def _record_run(
        self,
        started_ts: int,
        result: DigestResult,
        *,
        status: str | None = None,
        error: str | None = None,
    ) -> None:
        try:
            self.memory.record_digest_run(
                run_type="l1",
                started_ts=started_ts,
                finished_ts=now_ms(),
                model=result.model_used,
                raw_events=result.events_scanned,
                raw_chars=result.raw_chars,
                compacted_chars=result.compacted_chars,
                compression_ratio=result.compression_ratio,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                sessions_created=result.sessions_created,
                memories_affected=0,
                status=status or result.status,
                error=error if error is not None else result.error,
            )
        except Exception as exc:  # pragma: no cover - defensive
            warnings.warn(f"failed to record L1 digest run ({exc})")

    def _build_patterns(
        self, events: Sequence[RawEvent], chunks: Sequence[Chunk]
    ) -> list[dict[str, Any]]:
        """Daily aggregate patterns for every day touched by this scan."""
        if not events:
            return []
        sessions_by_day: Counter[int] = Counter()
        events_by_day: Counter[int] = Counter()
        for event in events:
            events_by_day[_day_start(event.ts)] += 1
        for chunk in chunks:
            sessions_by_day[_day_start(chunk.start_ts)] += 1

        patterns: list[dict[str, Any]] = []
        for day_start in sorted(events_by_day):
            day_end = day_start + 24 * 60 * 60 * 1000
            app_stats = self.raw.get_behavior_stats(day_start, day_end, group_by="app")
            context_stats = self.raw.get_behavior_stats(
                day_start, day_end, group_by="context"
            )
            metrics = {
                "date": _day_label(day_start),
                "events": events_by_day[day_start],
                "sessions": sessions_by_day[day_start],
                "total_duration_sec": app_stats["total_duration_sec"],
                "active_duration_sec": app_stats["active_duration_sec"],
                "idle_duration_sec": app_stats["idle_duration_sec"],
                "top_apps": app_stats["groups"][:5],
                "top_contexts": context_stats["groups"][:5],
                "top_commands": app_stats["top_commands"][:5],
                "top_domains": app_stats["top_domains"][:5],
            }
            patterns.append(
                {
                    "period_start_ts": day_start,
                    "period_end_ts": day_end,
                    "label": _day_label(day_start),
                    "metrics": metrics,
                }
            )
        return patterns


# --------------------------------------------------------------- L2 helpers
def _clip_text(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _format_local_time(ts_ms: Any) -> str:
    try:
        value = int(ts_ms)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return datetime.fromtimestamp(value / 1000).strftime("%Y-%m-%d %H:%M")


def _session_prompt_item(session: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": session.get("id"),
        "start_ts": session.get("start_ts"),
        "end_ts": session.get("end_ts"),
        "start_time": _format_local_time(session.get("start_ts")),
        "end_time": _format_local_time(session.get("end_ts")),
        "title": _clip_text(session.get("title"), 300),
        "summary": _clip_text(session.get("summary"), 1500),
        "project": str(session.get("project") or ""),
        "people": list(session.get("people") or []),
        "decisions": [_clip_text(item, 240) for item in (session.get("decisions") or [])][:10],
        "open_questions": [
            _clip_text(item, 240) for item in (session.get("open_questions") or [])
        ][:10],
    }


def _memory_prompt_item(memory: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "category": str(memory.get("category") or ""),
        "key": str(memory.get("key") or ""),
        "content": _clip_text(memory.get("content"), 1200),
        "confidence": memory.get("confidence"),
    }


class ConsolidationWorker:
    """L2 daily consolidation: sessions + memories -> durable memories."""

    name = "consolidation"

    SYSTEM_PROMPT = (
        "You are Memex, a long-term personal memory consolidator and candid "
        "daily coach. You receive newly digested sessions, existing active "
        "memories, and optional privacy-redacted raw_evidence snippets from "
        "today's actual prompts, IM messages, clipboard, and terminal commands. "
        "Extract durable facts, update the memory graph, and produce an honest "
        "daily brief with actionable reflections. Return a single JSON object "
        "with exactly these keys:\n"
        '{"memory_operations": [{"op": "add" | "update" | "deprecate", '
        '"category": "project" | "decision" | "person" | "preference" | "habit" '
        '| "open_question", "key": "stable short key", "content": "concise '
        'content", "confidence": 0.0-1.0}], '
        '"daily_digest": {"title": "...", "summary": "one short overview sentence", '
        '"narrative": ["one concise item per distinct task or topic (1-2 short '
        'sentences max; never merge multiple unrelated tasks into one paragraph)"], '
        '"highlights": ["..."], "open_questions": ["..."], '
        '"reflections": [{"category": "prompt_clarity" | "communication" | "workflow", '
        '"scene": "time + person/tool/context", '
        '"evidence": "short exact quote or concrete observed behavior", '
        '"issue": "direct, candid critique of what was ambiguous, impolite, or inefficient", '
        '"suggestion": "concrete, constructive rewrite or actionable alternative"}]}}\n'
        "Rules:\n"
        "1. Focus strictly on the USER's own active workstreams and personal "
        "tasks. Exclude passive group-chat chatter where the user did not "
        "participate, and do not store other people's unrelated projects or "
        "incidents as the user's memories.\n"
        "2. Distinguish real engineering/product work from evaluation or test "
        "samples: if sessions show standardized benchmark/eval prompts (e.g., "
        "inputs/... -> output/..., fictional companies, mock tasks like "
        "contract review, scheduling, PPT generation, retail analytics, or "
        "coding puzzles) executed inside an Agent UI or on "
        "environment_context.test_hosts, NEVER create standalone project or "
        "open_question memories for those mock sample tasks and NEVER put "
        "sample topics in daily_digest.title. Attribute them to the user's "
        "actual evaluation/testing workstream instead.\n"
        "3. Pay attention to each session's local start_time and end_time: "
        "anchor daily_digest.title and summary on the latest day's main "
        "workstreams, and explicitly note if an item occurred the previous "
        "evening instead of letting spillover dominate today's title.\n"
        "4. Omit or briefly mention routine low-value browsing (news reading, "
        "daily quizzes/check-ins); keep daily_digest.narrative focused on the "
        "user's real mainlines and unfinished personal tasks (one short item "
        "per distinct topic).\n"
        "5. Use add for new durable facts about the user's own projects/"
        "decisions/preferences/todos, update to refine an existing memory "
        "with the same category+key, and deprecate when contradicted or "
        "obsolete. Keep each key short and stable.\n"
        "6. For daily_digest.reflections: be direct and point out real flaws "
        "first (e.g., vague or ambiguous AI prompts that caused rework, blunt/"
        "impolite/defensive replies to colleagues or clients, or avoidable "
        "workflow friction), AND always follow with a concrete, constructive "
        "rewrite or better approach. Every reflection MUST be grounded in "
        "concrete evidence from raw_evidence or new_sessions — never invent "
        "quotes or output generic platitudes. Return 0-4 high-signal items "
        "(empty list if no solid evidence today).\n"
        "7. Preserve the user's language (Chinese or English) exactly as seen. "
        "Return JSON only, with no prose or code fences."
    )

    def __init__(
        self,
        raw_store: RawStore | None = None,
        memory_store: MemoryStore | None = None,
        router: ModelRouter | None = None,
        cursor_name: str = DEFAULT_L2_CURSOR_NAME,
        lock_timeout: float = LOCK_TIMEOUT_SEC,
        daily_report_config: DailyReportConfig | None = None,
        digestion_config: DigestionConfig | None = None,
        context_config: ContextConfig | None = None,
    ) -> None:
        config = load_config()
        self.config = config
        self.raw = raw_store or RawStore(config.raw_db_path)
        self.memory = memory_store or MemoryStore(config.memory_db_path)
        self.runtime_dir = _runtime_dir(config, self.memory)
        self.user_config = load_user_config(config.config_path)
        self.digestion = (
            digestion_config
            if digestion_config is not None
            else load_digestion_config(self.user_config)
        )
        self.daily_report = (
            daily_report_config
            if daily_report_config is not None
            else load_daily_report_config(self.user_config)
        )
        self.context_config = (
            context_config
            if context_config is not None
            else load_context_config(self.user_config)
        )
        self.privacy = PrivacyFilter(
            PrivacyConfig.from_dict(self.user_config.get("privacy"))
        )
        llm_config = load_llm_config(self.user_config)
        self.router = router if router is not None else ModelRouter(llm_config)
        self.cursor_name = cursor_name
        self.lock_timeout = max(0.0, float(lock_timeout))

    # ------------------------------------------------------------------ run
    def run(
        self,
        dry_run: bool = False,
        limit: int = DEFAULT_L2_LIMIT,
        profile_override: str | None = None,
    ) -> ConsolidationResult:
        started_ts = now_ms()
        cursor_before = self.memory.get_cursor(self.cursor_name)

        with _digest_lock(
            self.runtime_dir,
            "digest_l2",
            enabled=not dry_run,
            timeout=self.lock_timeout,
        ) as acquired:
            if not acquired:
                return ConsolidationResult(
                    dry_run=dry_run,
                    cursor_before=cursor_before,
                    cursor_after=cursor_before,
                    status="locked",
                    error="another L2 consolidation is already running",
                )

            sessions = self.memory.get_sessions_after(cursor_before, limit=limit)
            if not sessions:
                return ConsolidationResult(
                    dry_run=dry_run,
                    cursor_before=cursor_before,
                    cursor_after=cursor_before,
                )

            if profile_override is None and not _router_has_profiles(self.router, "l2"):
                result = ConsolidationResult(
                    dry_run=dry_run,
                    cursor_before=cursor_before,
                    cursor_after=cursor_before,
                    sessions_processed=len(sessions),
                    status="skipped_no_llm",
                    error="no L2 LLM profile is configured",
                )
                if not dry_run:
                    self._record_run(started_ts, sessions, result)
                return result

            memories = self.memory.list_active_memories(
                limit=DEFAULT_ACTIVE_MEMORY_LIMIT
            )
            period_start = min(int(session["start_ts"]) for session in sessions)
            period_end = max(int(session["end_ts"]) for session in sessions)
            raw_evidence = self._collect_reflection_evidence(period_start, period_end)
            prompt_payload: dict[str, Any] = {
                "new_sessions": [
                    _session_prompt_item(session) for session in sessions
                ],
                "active_memories": [
                    _memory_prompt_item(memory) for memory in memories
                ],
            }
            if not self.context_config.is_empty:
                prompt_payload["environment_context"] = (
                    self.context_config.to_prompt_dict()
                )
            if raw_evidence:
                prompt_payload["raw_evidence"] = raw_evidence
            user_prompt = json.dumps(
                prompt_payload,
                ensure_ascii=False,
                indent=2,
            )

            try:
                response = self.router.complete_json(
                    tier="l2",
                    system_prompt=self.SYSTEM_PROMPT,
                    user_prompt=user_prompt,
                    profile_override=profile_override,
                )
            except Exception as exc:
                result = ConsolidationResult(
                    dry_run=dry_run,
                    cursor_before=cursor_before,
                    cursor_after=cursor_before,
                    sessions_processed=len(sessions),
                    status="error",
                    error=str(exc) or exc.__class__.__name__,
                )
                if not dry_run:
                    self._record_run(started_ts, sessions, result)
                return result

            parsed = response.parsed_json if isinstance(response.parsed_json, Mapping) else {}
            raw_ops = parsed.get("memory_operations")
            operations = (
                [dict(item) for item in raw_ops if isinstance(item, Mapping)]
                if isinstance(raw_ops, (list, tuple))
                else []
            )
            raw_digest = parsed.get("daily_digest")
            daily_digest = dict(raw_digest) if isinstance(raw_digest, Mapping) else {}
            session_ids = [int(session["id"]) for session in sessions]
            last_session_id = session_ids[-1]

            result = ConsolidationResult(
                dry_run=dry_run,
                cursor_before=cursor_before,
                cursor_after=cursor_before if dry_run else last_session_id,
                sessions_processed=len(sessions),
                prompt_tokens=int(response.usage.prompt_tokens),
                completion_tokens=int(response.usage.completion_tokens),
                model_used=response.model,
                memory_operations=operations,
                daily_digest=daily_digest,
            )

            if dry_run:
                return result

            try:
                counts = self.memory.apply_memory_operations(operations, session_ids)
                result.memories_added = int(counts.get("added", 0))
                result.memories_updated = int(counts.get("updated", 0))
                result.memories_deprecated = int(counts.get("deprecated", 0))
                result.memories_skipped = int(counts.get("skipped", 0))

                if daily_digest:
                    label = str(daily_digest.get("title") or "").strip()
                    if not label:
                        label = (
                            datetime.fromtimestamp(period_start / 1000)
                            .date()
                            .isoformat()
                            + " daily digest"
                        )
                    metrics = dict(daily_digest)
                    metrics["session_ids"] = session_ids
                    metrics["session_count"] = len(session_ids)
                    self.memory.replace_pattern(
                        period_start_ts=period_start,
                        period_end_ts=period_end,
                        pattern_type=DAILY_DIGEST_PATTERN_TYPE,
                        label=_clip_text(label, 200),
                        metrics=metrics,
                    )
                    result.patterns_written = 1

                self.memory.set_cursor(self.cursor_name, last_session_id)
            except Exception as exc:  # pragma: no cover - defensive
                result.cursor_after = cursor_before
                result.status = "error"
                result.error = str(exc) or exc.__class__.__name__
                self._record_run(started_ts, sessions, result)
                return result

            if self.daily_report.enabled:
                report_path = self._maybe_write_daily_report(
                    period_end=period_end,
                    daily_digest=daily_digest,
                    sessions=sessions,
                    operations=operations,
                    model_used=result.model_used,
                )
                if report_path is not None:
                    result.report_path = str(report_path)

            pruned = self._maybe_prune_raw()
            if any(pruned.values()):
                result.raw_pruned = pruned

            self._record_run(started_ts, sessions, result)
            return result

    # ------------------------------------------------------------ internals
    @staticmethod
    def _looks_like_shell_snippet(text: str) -> bool:
        stripped = text.strip()
        lowered = stripped.lower()
        if lowered.startswith(_SHELL_PREFIXES):
            return True
        if (" | grep " in lowered or "2>&1" in lowered or "--format " in lowered) and not any(
            "\u4e00" <= ch <= "\u9fff" for ch in stripped
        ):
            return True
        return False

    def _collect_reflection_evidence(
        self, period_start: int, period_end: int
    ) -> list[dict[str, Any]]:
        """Pull privacy-redacted high-signal raw snippets across the full day."""
        try:
            events = self.raw.get_events_between(
                period_start,
                period_end,
                sources=("im", "clipboard", "browser", "terminal"),
                limit=1200,
            )
        except Exception:
            return []
        if not events:
            return []

        # Collect candidates with priority tiers so high-signal conversations
        # and prompts are never crowded out by repetitive shell/log copies.
        # Tier 0: IM OCR & AI/collab chat pages
        # Tier 1: Prose clipboard copies (prompts, replies)
        # Tier 2: Other browser page_content & terminal commands
        candidates: list[tuple[int, int, dict[str, Any]]] = []
        seen_keys: dict[str, int] = {}

        for event in events:
            source = str(event.get("source") or "")
            event_type = str(event.get("event_type") or "")
            if source == "browser" and event_type != "page_content":
                continue

            raw_text = str(event.get("text_content") or "").strip()
            if source == "terminal" and not raw_text:
                payload = event.get("payload")
                if isinstance(payload, Mapping):
                    raw_text = str(payload.get("command") or "").strip()
            if len(raw_text) < 8:
                continue

            # Skip pure URLs, token-like strings, and repetitive shell copies.
            if source == "clipboard":
                if raw_text.startswith(("http://", "https://")) and " " not in raw_text:
                    continue
                if " " not in raw_text and len(raw_text) > 40 and raw_text.isascii():
                    continue
                if self._looks_like_shell_snippet(raw_text):
                    continue

            redacted, _ = self.privacy.redact_text(raw_text)
            cleaned = " ".join(str(redacted).split())
            if len(cleaned) < 8:
                continue

            context = _clip_text(
                event.get("context_key") or event.get("app") or "", 60
            )
            ctx_lower = context.lower()

            if source == "browser":
                # Drop browser captures that are just pasted shell one-liners.
                body_after_title = cleaned.split(" ", 2)[-1] if " " in cleaned else cleaned
                if self._looks_like_shell_snippet(body_after_title):
                    continue

            is_ai_or_collab = source == "browser" and any(
                hint in ctx_lower for hint in _AI_CHAT_CONTEXT_HINTS
            )
            if source == "im" or is_ai_or_collab:
                tier = 0
                clip_len = 420
            elif source == "clipboard":
                tier = 1
                clip_len = 300
            else:
                tier = 2
                clip_len = 220

            clipped = _clip_text(cleaned, clip_len)
            # Deduplicate repeated snapshots of the same page/chat; prefer the
            # longest (most complete) snapshot for a given prefix.
            dedupe_key = f"{source}:{ctx_lower}:{clipped[:64]}"
            ts_ms = int(event.get("ts") or 0)
            entry = {
                "time": _format_clock(ts_ms) if ts_ms else "",
                "source": source,
                "context": context,
                "text": clipped,
            }
            existing_idx = seen_keys.get(dedupe_key)
            if existing_idx is not None:
                prev_tier, prev_ts, prev_entry = candidates[existing_idx]
                if len(clipped) > len(prev_entry["text"]):
                    candidates[existing_idx] = (min(prev_tier, tier), ts_ms or prev_ts, entry)
                continue

            seen_keys[dedupe_key] = len(candidates)
            candidates.append((tier, ts_ms, entry))

        # Sort by priority tier first, then spread across the full day.
        by_tier: dict[int, list[tuple[int, dict[str, Any]]]] = {0: [], 1: [], 2: []}
        for tier, ts_ms, entry in candidates:
            by_tier[tier].append((ts_ms, entry))

        selected: list[tuple[int, dict[str, Any]]] = []
        total_chars = 0
        for tier in (0, 1, 2):
            bucket = by_tier[tier]
            if not bucket:
                continue
            # Evenly stride through the bucket if it exceeds remaining slots.
            remaining_slots = MAX_REFLECTION_EVIDENCE_ITEMS - len(selected)
            if remaining_slots <= 0:
                break
            if len(bucket) > remaining_slots:
                step = len(bucket) / remaining_slots
                sampled = [bucket[int(i * step)] for i in range(remaining_slots)]
            else:
                sampled = bucket
            for ts_ms, entry in sampled:
                text_len = len(entry["text"])
                if total_chars + text_len > MAX_REFLECTION_EVIDENCE_CHARS:
                    continue
                total_chars += text_len
                selected.append((ts_ms, entry))
                if len(selected) >= MAX_REFLECTION_EVIDENCE_ITEMS:
                    break

        selected.sort(key=lambda pair: pair[0])
        return [entry for _, entry in selected]

    def _maybe_prune_raw(self) -> dict[str, int]:
        """Delete already-digested raw.db data older than ``raw_retention_days``."""
        retention_days = int(getattr(self.digestion, "raw_retention_days", 0) or 0)
        if retention_days <= 0:
            return {"events": 0, "spans": 0, "media_frames": 0}
        try:
            l1_cursor = self.memory.get_cursor(DEFAULT_CURSOR_NAME)
            if l1_cursor <= 0:
                return {"events": 0, "spans": 0, "media_frames": 0}
            cutoff_ts = now_ms() - retention_days * MS_PER_DAY
            return self.raw.prune_digested_before(cutoff_ts, max_event_id=l1_cursor)
        except Exception as exc:  # pragma: no cover - defensive
            warnings.warn(f"failed to prune expired raw.db records ({exc})")
            return {"events": 0, "spans": 0, "media_frames": 0}
    def _maybe_write_daily_report(
        self,
        *,
        period_end: int,
        daily_digest: Mapping[str, Any],
        sessions: Sequence[Mapping[str, Any]],
        operations: Sequence[Mapping[str, Any]],
        model_used: str,
    ) -> Path | None:
        """Render the optional HTML daily brief after a successful L2 run."""
        try:
            day_dt = datetime.fromtimestamp(period_end / 1000)
            date_label = day_dt.date().isoformat()
            day_start_dt = day_dt.replace(hour=0, minute=0, second=0, microsecond=0)
            day_start_ms = int(day_start_dt.timestamp() * 1000)
            day_end_ms = day_start_ms + 24 * 60 * 60 * 1000
            behavior_stats: Mapping[str, Any] | None = None
            try:
                behavior_stats = self.raw.get_behavior_stats(
                    day_start_ms, day_end_ms, group_by="app"
                )
            except Exception:
                behavior_stats = None

            output_dir = self.daily_report.resolved_output_dir(self.config)
            report_path = write_daily_report(
                output_dir=output_dir,
                date_label=date_label,
                daily_digest=daily_digest,
                sessions=sessions,
                memory_operations=operations,
                behavior_stats=behavior_stats,
                model_used=model_used,
                template_path=self.daily_report.template_path,
            )
            if self.daily_report.auto_open:
                self._open_report_in_browser(report_path)
            return report_path
        except Exception as exc:  # pragma: no cover - defensive
            warnings.warn(f"failed to write L2 daily HTML report ({exc})")
            return None

    @staticmethod
    def _open_report_in_browser(report_path: Path) -> bool:
        """Open the generated HTML report in the user's default browser."""
        try:
            if sys.platform == "darwin":
                subprocess.Popen(
                    ["/usr/bin/open", str(report_path)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            return bool(webbrowser.open(report_path.resolve().as_uri()))
        except Exception as exc:  # pragma: no cover - defensive
            warnings.warn(f"failed to auto-open L2 daily HTML report ({exc})")
            return False
    def _record_run(
        self,
        started_ts: int,
        sessions: Sequence[Mapping[str, Any]],
        result: ConsolidationResult,
    ) -> None:
        try:
            self.memory.record_digest_run(
                run_type="l2",
                started_ts=started_ts,
                finished_ts=now_ms(),
                model=result.model_used,
                raw_events=len(sessions),
                raw_chars=0,
                compacted_chars=0,
                compression_ratio=0.0,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                sessions_created=0,
                memories_affected=(
                    result.memories_added
                    + result.memories_updated
                    + result.memories_deprecated
                ),
                status=result.status,
                error=result.error,
            )
        except Exception as exc:  # pragma: no cover - defensive
            warnings.warn(f"failed to record L2 digest run ({exc})")