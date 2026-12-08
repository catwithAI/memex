from __future__ import annotations

import json
import urllib.error
from pathlib import Path

import pytest

from memex import worker as worker_module
from memex.memory_store import MemoryStore
from memex.raw_store import RawStore
from memex.worker import (
    Chunk,
    DigestWorker,
    HeuristicSummarizer,
    OpenAICompatSummarizer,
    RawEvent,
    _chat_completions_url,
    build_summarizer,
    group_events,
)

from conftest import BASE_TS, DAY_MS


def _event(
    event_id: int,
    ts: int,
    *,
    source: str = "terminal",
    repo: str | None = None,
    context_key: str = "",
    command: str | None = None,
) -> RawEvent:
    payload = {}
    if repo:
        payload["git_repo"] = repo
    if command:
        payload["command"] = command
    return RawEvent(
        id=event_id,
        ts=ts,
        source=source,
        event_type="cmd_exec" if source == "terminal" else "page_visit",
        context_key=context_key,
        text_content=command or "",
        payload=payload,
    )


# ------------------------------------------------------------------ chunking
def test_group_events_splits_on_large_gap() -> None:
    events = [
        _event(1, BASE_TS, repo="memex"),
        _event(2, BASE_TS + 21 * 60_000, repo="memex"),
    ]
    chunks = group_events(events)
    assert len(chunks) == 2
    assert chunks[0].event_ids == [1]
    assert chunks[1].event_ids == [2]


def test_group_events_keeps_gap_at_threshold_together() -> None:
    events = [
        _event(1, BASE_TS, repo="memex"),
        _event(2, BASE_TS + 20 * 60_000, repo="memex"),
    ]
    assert len(group_events(events)) == 1


def test_group_events_splits_on_project_switch() -> None:
    events = [
        _event(1, BASE_TS, repo="repo-a"),
        _event(2, BASE_TS + 10 * 60_000, repo="repo-b"),
    ]
    chunks = group_events(events)
    assert len(chunks) == 2
    assert chunks[0].project == "repo-a"
    assert chunks[1].project == "repo-b"


def test_group_events_ignores_quick_tab_switch() -> None:
    events = [
        _event(1, BASE_TS, repo="repo-a"),
        _event(2, BASE_TS + 30_000, repo="repo-b"),
        _event(3, BASE_TS + 60_000, repo="repo-a"),
    ]
    chunks = group_events(events)
    assert len(chunks) == 1
    assert chunks[0].project == "repo-a"


def test_group_events_fills_missing_project_and_accepts_dicts() -> None:
    chunks = group_events(
        [
            {"id": 1, "ts": BASE_TS, "source": "system", "context_key": "", "payload": {}},
            {"id": 2, "ts": BASE_TS + 1000, "source": "terminal", "context_key": "proj",
             "payload": {"git_repo": "proj"}},
        ]
    )
    assert len(chunks) == 1
    assert chunks[0].project == "proj"
    assert chunks[0].duration_sec == 1.0
    assert chunks[0].event_ids == [1, 2]


# ---------------------------------------------------------------- heuristic
def test_heuristic_summarizer_extracts_signal() -> None:
    chunk = Chunk(
        events=[
            _event(1, BASE_TS, repo="memex", command="pytest -q"),
            _event(2, BASE_TS + 60_000, source="browser", context_key="github.com"),
        ],
        project="memex",
    )
    chunk.events[1].payload.update(
        {"domain": "github.com", "title": "memex repository"}
    )
    chunk.events[0].text_content = "pytest -q\nDecided to ship phase 3\nShould we add OCR?"

    summary = HeuristicSummarizer().summarize(chunk)
    assert summary.title.startswith("memex:")
    assert "pytest -q" in summary.summary
    assert "github.com" in summary.summary
    assert summary.project == "memex"
    assert any("Decided" in item for item in summary.decisions)
    assert any("OCR" in item for item in summary.open_questions)


def test_heuristic_summarizer_is_deterministic() -> None:
    chunk = Chunk(events=[_event(1, BASE_TS, repo="memex", command="ls")], project="memex")
    first = HeuristicSummarizer().summarize(chunk)
    second = HeuristicSummarizer().summarize(chunk)
    assert first == second


# ------------------------------------------------------------------- factory
def test_build_summarizer_defaults_to_heuristic() -> None:
    assert isinstance(build_summarizer({}), HeuristicSummarizer)


def test_build_summarizer_uses_openai_when_configured() -> None:
    summarizer = build_summarizer(
        {
            "MEMEX_LLM_API_KEY": "sk-test",
            "MEMEX_LLM_BASE_URL": "https://api.example.com/v1",
            "MEMEX_LLM_MODEL": "test-model",
        }
    )
    assert isinstance(summarizer, OpenAICompatSummarizer)
    assert isinstance(summarizer.fallback, HeuristicSummarizer)


def test_build_summarizer_explicit_modes() -> None:
    configured = {
        "MEMEX_LLM_API_KEY": "sk-test",
        "MEMEX_LLM_BASE_URL": "https://api.example.com/v1",
        "MEMEX_LLM_MODEL": "test-model",
    }
    assert isinstance(
        build_summarizer({**configured, "MEMEX_SUMMARIZER": "heuristic"}),
        HeuristicSummarizer,
    )
    with pytest.raises(ValueError):
        build_summarizer({"MEMEX_SUMMARIZER": "openai"})


def test_chat_completions_url_variants() -> None:
    assert (
        _chat_completions_url("https://api.openai.com/v1")
        == "https://api.openai.com/v1/chat/completions"
    )
    assert (
        _chat_completions_url("https://api.openai.com")
        == "https://api.openai.com/v1/chat/completions"
    )
    assert (
        _chat_completions_url("https://api.openai.com/v1/chat/completions")
        == "https://api.openai.com/v1/chat/completions"
    )
    assert _chat_completions_url("https://x.test/v1/") == "https://x.test/v1/chat/completions"


def test_openai_summarizer_http_roundtrip(monkeypatch) -> None:
    captured: dict = {}
    content = {
        "title": "memex work",
        "summary": "Implemented the worker.",
        "project": "memex",
        "people": ["Alice"],
        "decisions": ["Use heuristic fallback"],
        "open_questions": ["Add embeddings?"],
    }

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def read(self):
            return json.dumps(
                {"choices": [{"message": {"content": json.dumps(content)}}]}
            ).encode()

    def fake_urlopen(request, timeout=0):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.data)
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(worker_module.urllib.request, "urlopen", fake_urlopen)
    summarizer = OpenAICompatSummarizer("sk-test", "https://api.example.com/v1", "m1")
    chunk = Chunk(events=[_event(1, BASE_TS, repo="memex", command="pytest")], project="memex")
    summary = summarizer.summarize(chunk)

    assert captured["url"] == "https://api.example.com/v1/chat/completions"
    assert captured["body"]["model"] == "m1"
    assert captured["body"]["temperature"] == 0
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    assert summary.title == "memex work"
    assert summary.people == ["Alice"]
    assert summary.project == "memex"


def test_openai_summarizer_strips_code_fences() -> None:
    chunk = Chunk(events=[_event(1, BASE_TS)], project="p")
    parsed = OpenAICompatSummarizer._parse_content(
        "```json\n" + json.dumps({"title": "t", "summary": "s"}) + "\n```", chunk
    )
    assert parsed.title == "t"
    assert parsed.summary == "s"
    assert parsed.project == "p"


def test_openai_summarizer_falls_back_on_failure(monkeypatch) -> None:
    def boom(request, timeout=0):
        raise urllib.error.URLError("network down")

    monkeypatch.setattr(worker_module.urllib.request, "urlopen", boom)
    summarizer = OpenAICompatSummarizer(
        "sk-test",
        "https://api.example.com/v1",
        "m1",
        fallback=HeuristicSummarizer(),
    )
    chunk = Chunk(events=[_event(1, BASE_TS, repo="memex", command="pytest")], project="memex")
    with pytest.warns(UserWarning):
        summary = summarizer.summarize(chunk)
    assert summary.title.startswith("memex:")
    assert "pytest" in summary.summary


# ------------------------------------------------------------------- digest
@pytest.fixture
def worker(seeded_raw, tmp_path: Path):
    memory = MemoryStore(tmp_path / "memory.db")
    instance = DigestWorker(
        raw_store=RawStore(seeded_raw.path),
        memory_store=memory,
        summarizer=HeuristicSummarizer(),
    )
    try:
        yield instance
    finally:
        memory.close()


def test_digest_dry_run_writes_nothing(worker: DigestWorker) -> None:
    result = worker.run(dry_run=True)
    assert result.dry_run is True
    assert result.events_scanned == 7
    assert result.chunks == 2
    assert result.sessions_created == 0
    assert result.patterns_written == 0
    assert result.cursor_before == 0
    assert result.cursor_after == 0
    assert len(result.summaries) == 2
    assert len(result.patterns) == 2

    assert worker.memory.get_counts()["sessions"] == 0
    assert worker.memory.get_counts()["patterns"] == 0
    assert worker.memory.get_cursor("events") == 0


def test_digest_end_to_end_and_idempotent(worker: DigestWorker) -> None:
    result = worker.run()
    assert result.events_scanned == 7
    assert result.chunks == 2
    assert result.sessions_created == 2
    assert result.patterns_written == 2
    assert result.cursor_before == 0
    assert result.cursor_after == 7
    assert worker.memory.get_cursor("events") == 7

    sessions = worker.memory.recent_sessions()
    assert len(sessions) == 2
    assert all(s["source_event_ids"] for s in sessions)
    titles = " ".join(s["title"] for s in sessions)
    assert "memex" in titles

    assert len(worker.memory.search_sessions("pytest")) == 1
    assert len(worker.memory.search_sessions("uv sync")) == 1

    patterns = worker.memory.query_patterns(pattern_type="daily_activity")
    assert len(patterns) == 2
    by_date = {p["label"]: p for p in patterns}
    assert by_date["2023-11-14"]["metrics"]["events"] == 6
    assert by_date["2023-11-14"]["metrics"]["sessions"] == 1
    assert by_date["2023-11-15"]["metrics"]["events"] == 1
    assert by_date["2023-11-14"]["metrics"]["top_domains"][0]["domain"] == "github.com"
    assert by_date["2023-11-14"]["metrics"]["top_apps"]

    second = worker.run()
    assert second.events_scanned == 0
    assert second.sessions_created == 0
    assert second.patterns_written == 0
    assert second.cursor_after == 7
    assert worker.memory.get_counts()["sessions"] == 2
    assert len(worker.memory.query_patterns()) == 2


def test_digest_limit_then_cursor_continues(worker: DigestWorker) -> None:
    first = worker.run(limit=3)
    assert first.events_scanned == 3
    assert first.chunks == 1
    assert first.sessions_created == 1
    assert first.cursor_after == 3
    assert worker.memory.get_cursor("events") == 3

    second = worker.run()
    assert second.events_scanned == 4
    assert second.cursor_before == 3
    assert second.cursor_after == 7
    assert worker.memory.get_counts()["sessions"] == 3


def test_digest_max_chunks_does_not_skip_events(worker: DigestWorker) -> None:
    first = worker.run(max_chunks=1)
    assert first.sessions_created == 1
    assert first.cursor_after == 6

    second = worker.run()
    assert second.events_scanned == 1
    assert second.sessions_created == 1
    assert second.cursor_after == 7
    assert worker.memory.get_counts()["sessions"] == 2


def test_digest_uses_heuristic_when_summarizer_breaks(seeded_raw, tmp_path: Path) -> None:
    class BrokenSummarizer:
        name = "broken"

        def summarize(self, chunk):
            raise RuntimeError("boom")

    memory = MemoryStore(tmp_path / "memory.db")
    try:
        instance = DigestWorker(
            raw_store=RawStore(seeded_raw.path),
            memory_store=memory,
            summarizer=BrokenSummarizer(),
        )
        with pytest.warns(UserWarning):
            result = instance.run()
        assert result.sessions_created == 2
        assert memory.get_counts()["sessions"] == 2
    finally:
        memory.close()


def test_digest_second_day_only(worker: DigestWorker) -> None:
    worker.memory.set_cursor("events", 6)
    result = worker.run()
    assert result.events_scanned == 1
    assert result.chunks == 1
    assert result.sessions_created == 1
    assert result.patterns_written == 1
    assert result.patterns[0]["label"] == "2023-11-15"