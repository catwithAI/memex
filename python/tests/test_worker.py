from __future__ import annotations

import fcntl
import json
import os
import urllib.error
from pathlib import Path

import pytest

from memex import worker as worker_module
from memex.config import LLMConfig, LLMProfile
from memex.llm import ModelRouter
from memex.memory_store import MemoryStore
from memex.raw_store import RawStore
from memex.worker import (
    DAILY_DIGEST_PATTERN_TYPE,
    DEFAULT_L2_CURSOR_NAME,
    Chunk,
    ConsolidationResult,
    ConsolidationWorker,
    DigestWorker,
    HeuristicSummarizer,
    OpenAICompatSummarizer,
    RawEvent,
    RouterSummarizer,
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


# ------------------------------------------------------- phase 3 helpers
def _profile(name: str, model: str) -> LLMProfile:
    return LLMProfile(
        name=name,
        base_url="https://api.example.com/v1",
        model=model,
        api_key="sk-test",
        max_retries=0,
    )


def _router(
    profiles: dict[str, LLMProfile],
    *,
    l1: tuple[str, ...] = (),
    l2: tuple[str, ...] = (),
    transport=None,
) -> ModelRouter:
    return ModelRouter(
        LLMConfig(profiles=profiles, l1_models=l1, l2_models=l2),
        env={},
        transport=transport,
    )


def _completion(content: dict, usage: dict | None = None) -> dict:
    body: dict = {"choices": [{"message": {"content": json.dumps(content)}}]}
    if usage is not None:
        body["usage"] = usage
    return body


def _worker(
    raw_db,
    tmp_path: Path,
    *,
    summarizer=None,
    router: ModelRouter | None = None,
) -> DigestWorker:
    memory = MemoryStore(tmp_path / "memory.db")
    return DigestWorker(
        raw_store=RawStore(raw_db.path),
        memory_store=memory,
        summarizer=summarizer,
        router=router,
    )


# ------------------------------------------------------- soft chunk splitting
def test_group_events_soft_splits_long_chunks() -> None:
    events = [
        _event(1 + index, BASE_TS + index * 10 * 60_000, repo="memex")
        for index in range(16)  # 150 minutes of 10-minute-separated activity
    ]
    chunks = group_events(events)
    assert len(chunks) == 2
    for chunk in chunks:
        assert chunk.end_ts - chunk.start_ts <= 90 * 60_000
    assert chunks[0].event_ids == list(range(1, 11))
    assert chunks[1].event_ids == list(range(11, 17))


def test_group_events_max_chunk_zero_disables_split() -> None:
    events = [
        _event(1 + index, BASE_TS + index * 10 * 60_000, repo="memex")
        for index in range(16)
    ]
    assert len(group_events(events, max_chunk_ms=0)) == 1


# ---------------------------------------------------------- settle window
def test_digest_settle_window_holds_back_active_tail(raw_db, tmp_path: Path) -> None:
    now = BASE_TS + DAY_MS
    old_id = raw_db.add_event(
        now - 60 * 60_000,
        "terminal",
        "cmd_exec",
        context_key="memex",
        text_content="pytest -q",
        payload={"command": "pytest -q", "git_repo": "memex"},
    )
    tail_id = raw_db.add_event(
        now - 5 * 60_000,
        "terminal",
        "cmd_exec",
        context_key="memex",
        text_content="uv sync",
        payload={"command": "uv sync", "git_repo": "memex"},
    )
    instance = _worker(raw_db, tmp_path, summarizer=HeuristicSummarizer())
    try:
        first = instance.run(now_ts=now)
        assert first.chunks == 1
        assert first.unsettled_chunks == 1
        assert first.sessions_created == 1
        assert first.cursor_after == old_id
        assert instance.memory.get_cursor("events") == old_id

        # The active tail is not re-processed and the cursor never moves past it.
        again = instance.run(now_ts=now)
        assert again.events_scanned == 1
        assert again.chunks == 0
        assert again.sessions_created == 0
        assert again.unsettled_chunks == 1
        assert again.cursor_after == old_id
        assert instance.memory.get_cursor("events") == old_id

        # Once it settles the tail is digested and the cursor advances.
        settled = instance.run(now_ts=now + 11 * 60_000)
        assert settled.chunks == 1
        assert settled.unsettled_chunks == 0
        assert settled.sessions_created == 1
        assert settled.cursor_after == tail_id
        assert instance.memory.get_cursor("events") == tail_id
    finally:
        instance.memory.close()


def test_digest_settle_minutes_zero_processes_active_tail(raw_db, tmp_path: Path) -> None:
    now = BASE_TS + DAY_MS
    raw_db.add_event(
        now - 60 * 60_000,
        "terminal",
        "cmd_exec",
        context_key="memex",
        text_content="pytest -q",
        payload={"command": "pytest -q", "git_repo": "memex"},
    )
    last_id = raw_db.add_event(
        now - 60_000,
        "terminal",
        "cmd_exec",
        context_key="memex",
        text_content="uv sync",
        payload={"command": "uv sync", "git_repo": "memex"},
    )
    instance = _worker(raw_db, tmp_path, summarizer=HeuristicSummarizer())
    try:
        result = instance.run(settle_minutes=0, now_ts=now)
        assert result.chunks == 2
        assert result.unsettled_chunks == 0
        assert result.sessions_created == 2
        assert result.cursor_after == last_id
    finally:
        instance.memory.close()


# ------------------------------------------------------------- file lock
def test_digest_l1_lock_prevents_overlap(
    seeded_raw, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("MEMEX_DATA_DIR", str(tmp_path))
    instance = _worker(seeded_raw, tmp_path, summarizer=HeuristicSummarizer())
    instance.lock_timeout = 0.0
    path = tmp_path / "digest_l1.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        blocked = instance.run()
        assert blocked.status == "locked"
        assert blocked.cursor_after == 0
        assert blocked.sessions_created == 0
        assert instance.memory.get_cursor("events") == 0
        assert instance.memory.get_counts()["sessions"] == 0
        assert instance.memory.get_recent_digest_runs(run_type="l1")[0]["status"] == (
            "locked"
        )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    try:
        resumed = instance.run()
        assert resumed.status == "ok"
        assert resumed.sessions_created == 2
        assert resumed.cursor_after == 7
    finally:
        instance.memory.close()


# ---------------------------------------------------- empty-chunk short circuit
def test_empty_chunk_advances_cursor_without_llm(raw_db, tmp_path: Path) -> None:
    class CountingSummarizer:
        name = "counting"

        def __init__(self) -> None:
            self.calls = 0

        def summarize(self, chunk):
            self.calls += 1
            return HeuristicSummarizer().summarize(chunk)

    now = BASE_TS + DAY_MS
    noise_id = raw_db.add_event(
        now - 60 * 60_000,
        "system",
        "app_focus",
        app="1Password",
        context_key="",
        text_content="unlock vault",
        payload={"app_name": "1Password"},
    )
    summarizer = CountingSummarizer()
    instance = _worker(raw_db, tmp_path, summarizer=summarizer)
    try:
        result = instance.run(now_ts=now)
        assert summarizer.calls == 0
        assert result.chunks == 1
        assert result.skipped_empty_chunks == 1
        assert result.sessions_created == 0
        assert result.cursor_after == noise_id
        assert instance.memory.get_cursor("events") == noise_id
    finally:
        instance.memory.close()


# ------------------------------------------- compaction + privacy + spans
def test_digest_compaction_redaction_and_spans(
    seeded_raw, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("MEMEX_SUMMARIZER", raising=False)
    secret = "sk-" + "a" * 24  # synthetic credential matching the redactor
    seeded_raw.add_event(
        BASE_TS + DAY_MS + 3_700_000,
        "terminal",
        "cmd_exec",
        app="zsh",
        context_key="memex",
        text_content=f"export TOKEN={secret}",
        payload={
            "command": f"curl -H 'Authorization: Bearer {secret}' https://x.test",
            "git_repo": "memex",
        },
    )

    captured: list[dict] = []

    def transport(url, payload, headers, timeout):
        captured.append(payload)
        return (
            200,
            _completion(
                {
                    "title": "memex work",
                    "summary": "Worked on the memory pipeline.",
                    "project": "memex",
                    "people": [],
                    "decisions": [],
                    "open_questions": [],
                },
                usage={"prompt_tokens": 100, "completion_tokens": 20},
            ),
        )

    router = _router(
        {"primary": _profile("primary", "primary-model")},
        l1=("primary",),
        transport=transport,
    )
    instance = _worker(seeded_raw, tmp_path, router=router)
    try:
        result = instance.run()
        assert result.status == "ok"
        assert result.model_used == "primary-model"
        assert result.prompt_tokens == 200  # two chunks x 100
        assert result.completion_tokens == 40
        assert result.skipped_empty_chunks == 0

        # Compaction observability.
        assert result.raw_chars > 0
        assert result.compacted_chars > 0
        assert 0.0 < result.compression_ratio < 1.0
        assert len(result.compaction) == 2
        first = result.compaction[0]
        assert "Focus Summary" in first["prompt_preview"]
        assert "Terminal" in first["prompt_preview"]
        assert (
            sum(entry["stats"]["redactions"] for entry in result.compaction) >= 1
        )

        # The prompt sent to the LLM is the redacted compacted text.
        prompt = "\n".join(item["messages"][1]["content"] for item in captured)
        assert "[REDACTED:API_KEY]" in prompt
        assert secret not in prompt
        assert "Terminal" in prompt

        runs = instance.memory.get_recent_digest_runs(run_type="l1")
        assert len(runs) == 1
        run = runs[0]
        assert run["status"] == "ok"
        assert run["model"] == "primary-model"
        assert run["prompt_tokens"] == 200
        assert run["raw_events"] == 8
        assert run["sessions_created"] == 2
        assert run["raw_chars"] > 0
        assert 0.0 < run["compression_ratio"] < 1.0
    finally:
        instance.memory.close()


# --------------------------------------------- router summarizer / fallback
def test_digest_router_falls_back_across_profiles_and_records_tokens(
    seeded_raw, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("MEMEX_SUMMARIZER", raising=False)
    calls = {"total": 0, "primary": 0, "backup": 0}

    def transport(url, payload, headers, timeout):
        calls["total"] += 1
        model = payload["model"]
        if model == "primary-model":
            calls["primary"] += 1
            return (500, {"error": "primary is down"})
        calls["backup"] += 1
        return (
            200,
            _completion(
                {
                    "title": "backup summary",
                    "summary": "Fallback profile handled it.",
                    "project": "memex",
                    "people": ["Alice"],
                    "decisions": ["ship it"],
                    "open_questions": [],
                },
                usage={"prompt_tokens": 50, "completion_tokens": 10},
            ),
        )

    router = _router(
        {
            "primary": _profile("primary", "primary-model"),
            "backup": _profile("backup", "backup-model"),
        },
        l1=("primary", "backup"),
        transport=transport,
    )
    instance = _worker(seeded_raw, tmp_path, router=router)
    assert isinstance(instance.summarizer, RouterSummarizer)
    try:
        result = instance.run()
        assert calls["primary"] >= 1
        assert calls["backup"] == 2
        assert result.model_used == "backup-model"
        assert result.prompt_tokens == 100
        assert result.completion_tokens == 20
        assert result.sessions_created == 2

        runs = instance.memory.get_recent_digest_runs(run_type="l1")
        assert runs[0]["model"] == "backup-model"
        assert runs[0]["prompt_tokens"] == 100
        assert runs[0]["completion_tokens"] == 20
        sessions = instance.memory.recent_sessions()
        assert any(s["title"] == "backup summary" for s in sessions)
        assert any("Alice" in s["people"] for s in sessions)
    finally:
        instance.memory.close()


def test_digest_stops_without_advancing_cursor_when_all_router_profiles_fail(
    seeded_raw, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("MEMEX_SUMMARIZER", raising=False)

    def transport(url, payload, headers, timeout):
        return (503, {"error": "unavailable"})

    router = _router(
        {"primary": _profile("primary", "primary-model")},
        l1=("primary",),
        transport=transport,
    )
    instance = _worker(seeded_raw, tmp_path, router=router)
    try:
        result = instance.run()
        assert result.status == "error"
        assert result.error
        assert result.sessions_created == 0
        assert result.cursor_after == result.cursor_before == 0
        assert result.model_used == ""
        assert result.prompt_tokens == 0
        assert instance.memory.get_counts()["sessions"] == 0
        runs = instance.memory.get_recent_digest_runs(run_type="l1")
        assert runs[0]["status"] == "error"
        assert runs[0]["error"]
    finally:
        instance.memory.close()


def test_digest_and_consolidation_inject_context_config_and_local_times(
    seeded_raw, tmp_path: Path, monkeypatch
) -> None:
    from memex.config import ContextConfig

    monkeypatch.delenv("MEMEX_SUMMARIZER", raising=False)
    l1_prompts: list[str] = []

    def l1_transport(url, payload, headers, timeout):
        l1_prompts.append(payload["messages"][1]["content"])
        return (
            200,
            {
                "model": "primary-model",
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "title": "eval miniapp work",
                                    "summary": "Tested local-model-eval.",
                                    "project": "blade-agent",
                                    "people": [],
                                    "decisions": [],
                                    "open_questions": [],
                                }
                            )
                        }
                    }
                ],
            },
        )

    ctx = ContextConfig(
        user_context="Blade Agent & local-model-eval engineering",
        test_hosts=("192.168.130.8",),
    )
    router = _router(
        {"primary": _profile("primary", "primary-model")},
        l1=("primary",),
        transport=l1_transport,
    )
    raw_store = RawStore(seeded_raw.path)
    instance = DigestWorker(
        raw_store=raw_store,
        memory_store=MemoryStore(tmp_path / "memory.db"),
        router=router,
        context_config=ctx,
    )
    try:
        res = instance.run()
        assert res.status == "ok"
        assert l1_prompts
        assert "Blade Agent & local-model-eval engineering" in l1_prompts[0]
        assert "192.168.130.8" in l1_prompts[0]

        l2_payloads: list[dict] = []

        def l2_transport(url, payload, headers, timeout):
            l2_payloads.append(json.loads(payload["messages"][1]["content"]))
            return (
                200,
                {
                    "model": "l2-model",
                    "usage": {"prompt_tokens": 30, "completion_tokens": 15},
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "memory_operations": [],
                                        "daily_digest": {
                                            "title": "local-model-eval",
                                            "summary": "Worked on eval miniapp.",
                                            "narrative": [],
                                            "highlights": [],
                                            "open_questions": [],
                                            "reflections": [],
                                        },
                                    }
                                )
                            }
                        }
                    ],
                },
            )

        l2_router = _router(
            {"l2": _profile("l2", "l2-model")},
            l2=("l2",),
            transport=l2_transport,
        )
        consolidator = ConsolidationWorker(
            raw_store=raw_store,
            memory_store=instance.memory,
            router=l2_router,
            context_config=ctx,
        )
        l2_res = consolidator.run()
        assert l2_res.status == "ok"
        assert len(l2_payloads) == 1
        assert l2_payloads[0]["environment_context"] == {
            "user_context": "Blade Agent & local-model-eval engineering",
            "test_hosts": ["192.168.130.8"],
        }
        first_session = l2_payloads[0]["new_sessions"][0]
        assert len(first_session["start_time"]) == 16  # YYYY-MM-DD HH:MM
        assert len(first_session["end_time"]) == 16
    finally:
        instance.memory.close()


# ------------------------------------------------------ L2 consolidation
def _seed_sessions(memory: MemoryStore) -> tuple[int, int]:
    first = memory.insert_session(
        start_ts=BASE_TS,
        end_ts=BASE_TS + 30 * 60_000,
        title="Session one",
        summary="Worked on the memex L1 pipeline.",
        project="memex",
        people=["Alice"],
        decisions=["Ship the L2 consolidation"],
    )
    second = memory.insert_session(
        start_ts=BASE_TS + 60 * 60_000,
        end_ts=BASE_TS + 90 * 60_000,
        title="Session two",
        summary="Reviewed memory operations and digests.",
        project="memex",
    )
    return first, second


def test_consolidation_applies_operations_writes_digest_and_advances_cursor(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(tmp_path / "memory.db")
    try:
        _, last_id = _seed_sessions(memory)
        memory.upsert_memory("project", "memex", "Old memex notes", confidence=0.4)
        memory.upsert_memory("preference", "old-editor", "Used an obsolete editor")

        captured: list[dict] = []

        def transport(url, payload, headers, timeout):
            captured.append(payload)
            return (
                200,
                _completion(
                    {
                        "memory_operations": [
                            {
                                "op": "add",
                                "category": "person",
                                "key": "alice",
                                "content": "Alice reviews memex changes",
                                "confidence": 0.8,
                            },
                            {
                                "op": "update",
                                "category": "project",
                                "key": "memex",
                                "content": "Memex is an L1/L2 memory system",
                                "confidence": 0.9,
                            },
                            {
                                "op": "deprecate",
                                "category": "preference",
                                "key": "old-editor",
                                "content": "",
                                "confidence": 0.0,
                            },
                        ],
                        "daily_digest": {
                            "title": "Daily 2023-11-14",
                            "summary": "Refined the memex pipeline.",
                            "highlights": ["L2 consolidation works"],
                            "open_questions": ["Add embeddings?"],
                        },
                    },
                    usage={"prompt_tokens": 300, "completion_tokens": 80},
                ),
            )

        router = _router(
            {"strong": _profile("strong", "strong-model")},
            l2=("strong",),
            transport=transport,
        )
        worker = ConsolidationWorker(memory_store=memory, router=router)
        result = worker.run()

        assert isinstance(result, ConsolidationResult)
        assert result.status == "ok"
        assert result.sessions_processed == 2
        assert result.memories_added == 1
        assert result.memories_updated == 1
        assert result.memories_deprecated == 1
        assert result.patterns_written == 1
        assert result.model_used == "strong-model"
        assert result.prompt_tokens == 300
        assert result.completion_tokens == 80
        assert result.cursor_after == last_id
        assert memory.get_cursor(DEFAULT_L2_CURSOR_NAME) == last_id

        # Prompt carries both the new sessions and the active memory context.
        prompt = captured[0]["messages"][1]["content"]
        assert "Session one" in prompt
        assert "Old memex notes" in prompt

        memories = {item["key"]: item for item in memory.list_memories(limit=50)}
        assert memories["alice"]["content"] == "Alice reviews memex changes"
        assert memories["memex"]["content"] == "Memex is an L1/L2 memory system"
        assert memories["old-editor"]["confidence"] == 0

        patterns = memory.query_patterns(pattern_type=DAILY_DIGEST_PATTERN_TYPE)
        assert len(patterns) == 1
        assert patterns[0]["label"] == "Daily 2023-11-14"
        assert patterns[0]["metrics"]["summary"] == "Refined the memex pipeline."
        assert patterns[0]["metrics"]["session_count"] == 2

        runs = memory.get_recent_digest_runs(run_type="l2")
        assert len(runs) == 1
        assert runs[0]["status"] == "ok"
        assert runs[0]["model"] == "strong-model"
        assert runs[0]["memories_affected"] == 3
    finally:
        memory.close()


def test_consolidation_skips_without_llm_and_keeps_cursor(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "memory.db")
    try:
        _seed_sessions(memory)
        worker = ConsolidationWorker(
            memory_store=memory, router=ModelRouter(LLMConfig(), env={})
        )
        result = worker.run()

        assert result.status == "skipped_no_llm"
        assert result.error
        assert result.cursor_before == 0
        assert result.cursor_after == 0
        assert memory.get_cursor(DEFAULT_L2_CURSOR_NAME) == 0
        assert memory.get_counts()["patterns"] == 0

        runs = memory.get_recent_digest_runs(run_type="l2")
        assert len(runs) == 1
        assert runs[0]["status"] == "skipped_no_llm"
        assert runs[0]["error"]
    finally:
        memory.close()


def test_consolidation_does_not_advance_cursor_on_llm_failure(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "memory.db")
    try:
        _seed_sessions(memory)

        def transport(url, payload, headers, timeout):
            return (500, {"error": "down"})

        router = _router(
            {"strong": _profile("strong", "strong-model")},
            l2=("strong",),
            transport=transport,
        )
        worker = ConsolidationWorker(memory_store=memory, router=router)
        result = worker.run()

        assert result.status == "error"
        assert "500" in result.error
        assert result.cursor_after == 0
        assert memory.get_cursor(DEFAULT_L2_CURSOR_NAME) == 0
        assert memory.get_counts()["memories"] == 0
        assert memory.get_counts()["patterns"] == 0

        runs = memory.get_recent_digest_runs(run_type="l2")
        assert len(runs) == 1
        assert runs[0]["status"] == "error"
        assert runs[0]["error"]
    finally:
        memory.close()


def test_consolidation_no_new_sessions_makes_no_llm_call(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "memory.db")
    try:
        calls = {"count": 0}

        def transport(url, payload, headers, timeout):  # pragma: no cover - must not run
            calls["count"] += 1
            return (200, _completion({"memory_operations": [], "daily_digest": {}}))

        router = _router(
            {"strong": _profile("strong", "strong-model")},
            l2=("strong",),
            transport=transport,
        )
        worker = ConsolidationWorker(memory_store=memory, router=router)
        result = worker.run()

        assert calls["count"] == 0
        assert result.sessions_processed == 0
        assert result.status == "ok"
        assert result.cursor_after == 0
        assert memory.get_recent_digest_runs(run_type="l2") == []
    finally:
        memory.close()


def test_compaction_throttles_test_hosts_and_routes_terminal_ocr() -> None:
    from memex.compaction import CompactionConfig, Compactor
    from memex.privacy import PrivacyConfig, PrivacyFilter

    compactor = Compactor(
        PrivacyFilter(PrivacyConfig()),
        CompactionConfig(test_hosts=("192.168.130.8",), max_test_host_page_chars=80),
    )
    long_prompt = "请阅读当前工作区 inputs/staff_roster.csv " + ("排班约束说明 " * 50)
    events = [
        {
            "id": 1,
            "ts": BASE_TS,
            "source": "browser",
            "event_type": "page_content",
            "app": "browser",
            "context_key": "192.168.130.8",
            "text_content": long_prompt,
            "payload": {
                "url": "http://192.168.130.8:8020/agent",
                "domain": "192.168.130.8",
                "title": "Blade Agent",
            },
        },
        {
            "id": 2,
            "ts": BASE_TS + 1000,
            "source": "terminal",
            "event_type": "screen_ocr",
            "app": "com.googlecode.iterm2",
            "context_key": "agy — blade-agent",
            "text_content": "修复 local-model-eval 评测小程序 PR #5304",
            "payload": {"window_title": "agy — blade-agent"},
        },
    ]
    compacted = compactor.compact_chunk(events, [], project="blade-agent")
    assert "[input] 修复 local-model-eval 评测小程序 PR #5304" in compacted.prompt_text
    assert "## IM / Screen" not in compacted.prompt_text
    # Browser excerpt from test host should be throttled well below 550 chars.
    assert len(compacted.prompt_text) < 400


def test_digest_vlm_hybrid_mode_consumes_pending_vlm_frames(
    seeded_raw, tmp_path: Path, monkeypatch
) -> None:
    import sqlite3
    from memex.config import LLMConfig, VisualCaptureSettings

    monkeypatch.delenv("MEMEX_SUMMARIZER", raising=False)

    # Seed one pending_vlm frame with a dummy JPEG inside the first chunk's time range.
    img_path = tmp_path / "frame1.jpg"
    img_path.write_bytes(b"\xff\xd8\xff\xe0dummy-jpeg-bytes")
    with sqlite3.connect(seeded_raw.path) as conn:
        first_ts = conn.execute("SELECT MIN(ts) FROM events").fetchone()[0]
        conn.execute(
            "INSERT INTO media_frames (ts, app, window_title, phash, file_path, ocr_text, ocr_status, expired) "
            "VALUES (?, ?, ?, ?, ?, '', 'pending_vlm', 0)",
            (first_ts, "com.googlecode.iterm2", "agy — memex", "abcd", str(img_path)),
        )
        conn.commit()

    seen_models: list[str] = []
    l1_prompts: list[str] = []

    def transport(url, payload, headers, timeout):
        model = payload["model"]
        seen_models.append(model)
        content = payload["messages"][1]["content"]
        if model == "vlm-model":
            assert isinstance(content, list)
            assert any(part.get("type") == "image_url" for part in content)
            return (
                200,
                _completion(
                    {"visual_summary": "User was coding local-model-eval in iTerm2."},
                    usage={"prompt_tokens": 50, "completion_tokens": 15},
                ),
            )
        l1_prompts.append(content)
        return (
            200,
            _completion(
                {
                    "title": "local-model-eval coding",
                    "summary": "Worked on local-model-eval.",
                    "project": "blade-agent",
                    "people": [],
                    "decisions": [],
                    "open_questions": [],
                },
                usage={"prompt_tokens": 40, "completion_tokens": 10},
            ),
        )

    router = ModelRouter(
        LLMConfig(
            profiles={
                "l1": _profile("l1", "l1-model"),
                "vlm": _profile("vlm", "vlm-model"),
            },
            l1_models=("l1",),
            vlm_models=("vlm",),
        ),
        transport=transport,
    )
    raw_store = RawStore(seeded_raw.path)
    worker = DigestWorker(
        raw_store=raw_store,
        memory_store=MemoryStore(tmp_path / "memory.db"),
        router=router,
        visual_capture_config=VisualCaptureSettings(
            enabled=True, mode="hybrid", vlm_max_frames_per_chunk=4, vlm_delete_after_digest=True
        ),
    )
    try:
        res = worker.run()
        assert res.status == "ok"
        assert "vlm-model" in seen_models
        assert any("Visual Timeline (VLM)" in p for p in l1_prompts)
        assert any("local-model-eval in iTerm2" in p for p in l1_prompts)
        assert not img_path.exists()
        assert raw_store.get_pending_vlm_frames(0, 10**15) == []
    finally:
        worker.memory.close()
