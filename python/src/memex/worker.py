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
import urllib.request
import warnings
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Protocol, Sequence

from .config import load_config
from .memory_store import MemoryStore
from .raw_store import RawStore
from .util import now_ms, parse_json_object

DEFAULT_CURSOR_NAME = "events"
DAILY_PATTERN_TYPE = "daily_activity"
DEFAULT_CHUNK_GAP_MS = 20 * 60 * 1000  # 20 minutes
DEFAULT_PROJECT_SWITCH_GAP_MS = 5 * 60 * 1000  # 5 minutes
DEFAULT_SCAN_LIMIT = 500
MAX_PROMPT_EVENTS = 120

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
) -> list[Chunk]:
    """Split events into time/project chunks.

    A new chunk starts when the gap since the previous event exceeds ``gap_ms``
    or when the project changes after at least ``project_switch_gap_ms`` of
    separation.  This keeps an interleaved quick tab-switch from shattering a
    single working session.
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
    return chunks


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


# ------------------------------------------------------------------- worker
def _day_start(ts_ms: int) -> int:
    day = 24 * 60 * 60 * 1000
    return int(ts_ms) - (int(ts_ms) % day)


def _day_label(day_start_ts: int) -> str:
    return datetime.fromtimestamp(day_start_ts / 1000, tz=timezone.utc).date().isoformat()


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
    ) -> None:
        config = load_config()
        self.raw = raw_store or RawStore(config.raw_db_path)
        self.memory = memory_store or MemoryStore(config.memory_db_path)
        self.summarizer = summarizer or build_summarizer()
        self.fallback = HeuristicSummarizer()
        self.cursor_name = cursor_name
        self.chunk_gap_ms = chunk_gap_ms
        self.project_switch_gap_ms = project_switch_gap_ms

    # ------------------------------------------------------------------ run
    def run(
        self,
        dry_run: bool = False,
        limit: int = DEFAULT_SCAN_LIMIT,
        max_chunks: int | None = None,
    ) -> DigestResult:
        cursor_before = self.memory.get_cursor(self.cursor_name)
        raw_events = self.raw.get_events_after(cursor_before, limit=limit)
        if not raw_events:
            return DigestResult(
                dry_run=dry_run,
                cursor_before=cursor_before,
                cursor_after=cursor_before,
                events_scanned=0,
                chunks=0,
                sessions_created=0,
                patterns_written=0,
                summarizer=getattr(self.summarizer, "name", type(self.summarizer).__name__),
            )

        chunks = group_events(raw_events, self.chunk_gap_ms, self.project_switch_gap_ms)
        if max_chunks is not None:
            chunks = chunks[: max(0, int(max_chunks))]
        processed_events = [event for chunk in chunks for event in chunk.events]

        summaries: list[ChunkSummary] = []
        sessions_created = 0
        for chunk in chunks:
            summary = self._summarize(chunk)
            summaries.append(summary)
            if dry_run:
                continue
            self.memory.insert_session(
                start_ts=chunk.start_ts,
                end_ts=chunk.end_ts,
                title=summary.title,
                summary=summary.summary,
                project=summary.project or chunk.project,
                people=summary.people,
                decisions=summary.decisions,
                open_questions=summary.open_questions,
                source_event_ids=chunk.event_ids,
                created_ts=now_ms(),
            )
            sessions_created += 1

        patterns = self._build_patterns(processed_events, chunks)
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
                self.memory.set_cursor(self.cursor_name, processed_events[-1].id)

        cursor_after = (
            processed_events[-1].id if (not dry_run and processed_events) else cursor_before
        )
        return DigestResult(
            dry_run=dry_run,
            cursor_before=cursor_before,
            cursor_after=cursor_after,
            events_scanned=len(raw_events),
            chunks=len(chunks),
            sessions_created=sessions_created,
            patterns_written=patterns_written,
            summaries=[summary.to_dict() for summary in summaries],
            patterns=patterns,
            summarizer=getattr(self.summarizer, "name", type(self.summarizer).__name__),
        )

    # ------------------------------------------------------------ internals
    def _summarize(self, chunk: Chunk) -> ChunkSummary:
        try:
            return self.summarizer.summarize(chunk)
        except Exception as exc:
            warnings.warn(f"summarizer failed ({exc}); using heuristic fallback")
            return self.fallback.summarize(chunk)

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