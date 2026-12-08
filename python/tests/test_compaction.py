"""Unit tests for the five-layer compaction pipeline."""

from __future__ import annotations

from typing import Any, Mapping

import pytest

from memex.compaction import (
    CompactedChunk,
    CompactionConfig,
    CompactionStats,
    Compactor,
    _clean_page_content,
    estimate_tokens,
)
from memex.privacy import PrivacyConfig, PrivacyFilter

BASE_TS = 1_700_000_000_000


def event(
    event_id: int,
    offset_ms: int,
    source: str,
    event_type: str,
    *,
    app: str = "",
    context_key: str = "",
    text: str = "",
    payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": event_id,
        "ts": BASE_TS + int(offset_ms),
        "source": source,
        "event_type": event_type,
        "app": app,
        "context_key": context_key,
        "text_content": text,
        "payload": dict(payload or {}),
    }


def span(
    offset_sec: float,
    duration_sec: float,
    *,
    app: str = "com.googlecode.iterm2",
    app_name: str = "iTerm2",
    context_key: str = "",
    window_title: str = "",
    is_idle: bool = False,
) -> dict[str, Any]:
    start = BASE_TS + int(offset_sec * 1000)
    end = start + int(duration_sec * 1000)
    return {
        "start_ts": start,
        "end_ts": end,
        "duration_sec": float(duration_sec),
        "app": app,
        "app_name": app_name,
        "window_title": window_title,
        "context_key": context_key,
        "is_idle": is_idle,
        "input_events": 0,
    }


# ------------------------------------------------------------------- config
def test_compaction_config_defaults() -> None:
    config = CompactionConfig()
    assert config.max_token_budget == 3500
    assert config.max_page_content_chars == 550
    assert config.max_im_group_chars == 1800
    assert config.max_clipboard_chars == 240
    assert config.min_span_duration_sec == 3.0
    assert config.min_clipboard_chars == 4
    assert config.max_chars == 10500


def test_compaction_config_from_dict_overrides_and_falls_back() -> None:
    assert CompactionConfig.from_dict(None) == CompactionConfig()
    config = CompactionConfig.from_dict(
        {
            "max_token_budget": 1000,
            "max_page_content_chars": 100,
            "max_im_group_chars": 200,
            "max_clipboard_chars": 50,
            "min_span_duration_sec": 1.5,
            "min_clipboard_chars": 2,
            "unknown": "ignored",
        }
    )
    assert config.max_token_budget == 1000
    assert config.max_page_content_chars == 100
    assert config.max_im_group_chars == 200
    assert config.max_clipboard_chars == 50
    assert config.min_span_duration_sec == 1.5
    assert config.min_clipboard_chars == 2

    fallback = CompactionConfig.from_dict(
        {"max_token_budget": "not-a-number", "min_span_duration_sec": object()}
    )
    assert fallback.max_token_budget == 3500
    assert fallback.min_span_duration_sec == 3.0


def test_token_estimator_is_cjk_aware() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abc") == 1
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcdefgh") == 2
    assert estimate_tokens("你好世界") == 3
    assert estimate_tokens("你好世界") > estimate_tokens("abcdefgh")
    assert estimate_tokens("hello 你好") >= 2


def test_empty_chunk_has_no_signal() -> None:
    chunk = Compactor().compact_chunk([])
    assert isinstance(chunk, CompactedChunk)
    assert chunk.start_ts == 0
    assert chunk.end_ts == 0
    assert chunk.project == ""
    assert chunk.focus_summary == ""
    assert chunk.prompt_text == ""
    assert chunk.source_event_ids == []
    assert chunk.has_signal is False
    assert chunk.stats.raw_events == 0
    assert chunk.stats.compacted_chars == 0
    assert chunk.stats.estimated_tokens == 0
    assert chunk.stats.compression_ratio == 0.0


# ------------------------------------------------------------------ privacy
def test_privacy_exclusion_is_applied_before_compaction() -> None:
    events = [
        event(
            1,
            0,
            "system",
            "app_focus",
            app="com.1password.1password",
            text="password master password",
            payload={"app_name": "1Password"},
        ),
        event(
            2,
            1000,
            "terminal",
            "cmd_exec",
            app="zsh",
            context_key="memex",
            text="pytest -q",
            payload={"command": "pytest -q", "exit_code": 0, "git_repo": "memex"},
        ),
    ]
    spans = [
        span(0, 120, app="com.1password.1password", app_name="1Password"),
        span(0, 600, context_key="memex"),
    ]
    chunk = Compactor().compact_chunk(events, spans)

    assert chunk.stats.raw_events == 2
    assert chunk.stats.excluded_events == 1
    assert "password" not in chunk.prompt_text
    assert "1Password" not in chunk.focus_summary
    assert "pytest -q" in chunk.prompt_text
    assert chunk.has_signal is True


def test_privacy_redactions_are_counted_and_removed_from_prompt() -> None:
    api_key = "sk-" + "a" * 24
    events = [
        event(
            1,
            0,
            "terminal",
            "cmd_exec",
            app="zsh",
            text="export OPENAI_API_KEY=" + api_key,
            payload={"command": "export OPENAI_API_KEY=" + api_key},
        )
    ]
    chunk = Compactor().compact_chunk(events)
    assert api_key not in chunk.prompt_text
    assert "[REDACTED:API_KEY]" in chunk.prompt_text
    assert chunk.stats.redactions >= 1


def test_custom_domain_exclusion_is_honoured() -> None:
    privacy = PrivacyFilter(
        PrivacyConfig.from_dict(
            {"replace_defaults": True, "excluded_domains": ("bank.example",)}
        )
    )
    chunk = Compactor(privacy_filter=privacy).compact_chunk(
        [
            event(
                1,
                0,
                "browser",
                "page_visit",
                app="Chrome",
                text="balance",
                payload={
                    "url": "https://bank.example/account",
                    "title": "My Bank",
                    "domain": "bank.example",
                },
            ),
            event(
                2,
                1000,
                "terminal",
                "cmd_exec",
                app="zsh",
                text="pytest",
                payload={"command": "pytest"},
            ),
        ]
    )
    assert chunk.stats.excluded_events == 1
    assert "bank.example" not in chunk.prompt_text
    assert "pytest" in chunk.prompt_text


# -------------------------------------------------------------------- focus
def test_focus_summary_aggregates_spans_and_filters_noise() -> None:
    events = [
        event(
            1,
            0,
            "system",
            "app_focus",
            app="com.microsoft.VSCode",
            text="memex — worker.py",
            payload={"app_name": "Code", "window_title": "memex — worker.py"},
        ),
        event(
            2,
            10_000,
            "system",
            "app_focus",
            app="com.microsoft.VSCode",
            text="memex — compaction.py",
            payload={"app_name": "Code", "window_title": "memex — compaction.py"},
        ),
    ]
    spans = [
        span(0, 58 * 60, context_key="memex"),
        span(
            58 * 60,
            30 * 60,
            app="com.google.Chrome",
            app_name="Google Chrome",
            context_key="github.com",
        ),
        span(0, 3 * 60, app="com.electron.lark", app_name="飞书", context_key="项目群"),
        span(
            0,
            10 * 60,
            app="com.apple.loginwindow",
            app_name="loginwindow",
        ),
        span(
            0,
            10 * 60,
            app="com.tinyspeck.slackmacgap",
            app_name="Slack",
            context_key="general",
            is_idle=True,
        ),
        span(
            0,
            2,
            app="com.apple.finder",
            app_name="Finder",
            context_key="downloads",
        ),
    ]
    chunk = Compactor().compact_chunk(events, spans)

    assert "iTerm2 58m (memex)" in chunk.focus_summary
    assert "Google Chrome 30m (github.com)" in chunk.focus_summary
    assert "飞书 3m" in chunk.focus_summary
    assert "loginwindow" not in chunk.focus_summary
    assert "Slack" not in chunk.focus_summary
    assert "Finder" not in chunk.focus_summary
    assert chunk.stats.folded_app_focus == 2
    # app_focus events never appear as individual prompt lines.
    assert "worker.py" not in chunk.prompt_text
    assert "## Focus Summary" in chunk.prompt_text


def test_focus_falls_back_to_app_focus_frequency() -> None:
    events = [
        event(1, 0, "system", "app_focus", app="code", payload={"app_name": "Code"}),
        event(2, 1000, "system", "app_focus", app="code", payload={"app_name": "Code"}),
        event(
            3,
            2000,
            "system",
            "app_focus",
            app="chrome",
            payload={"app_name": "Chrome"},
        ),
    ]
    chunk = Compactor().compact_chunk(events)
    assert "Code x2" in chunk.focus_summary
    assert "Chrome x1" in chunk.focus_summary
    assert chunk.stats.folded_app_focus == 3
    # No semantic events survived, so the empty-chunk short circuit applies.
    assert chunk.stats.kept_items == 0
    assert chunk.has_signal is False


def test_has_signal_requires_semantic_items_or_one_active_minute() -> None:
    long_focus = Compactor().compact_chunk([], [span(0, 90)])
    assert long_focus.stats.kept_items == 0
    assert long_focus.has_signal is True
    assert long_focus.start_ts == BASE_TS
    assert long_focus.end_ts == BASE_TS + 90_000

    short_focus = Compactor().compact_chunk([], [span(0, 20)])
    assert short_focus.has_signal is False

    other_source = Compactor().compact_chunk(
        [event(1, 0, "meeting", "note", text="Design review notes")]
    )
    assert other_source.stats.kept_items == 1
    assert other_source.has_signal is True

    excluded = Compactor().compact_chunk(
        [event(1, 0, "system", "app_focus", app="loginwindow")]
    )
    assert excluded.has_signal is False


# ------------------------------------------------------------------ browser
def test_browser_drops_noise_merges_visits_and_cleans_text() -> None:
    url = "https://github.com/acme/memex"
    events = [
        event(
            1,
            0,
            "browser",
            "page_visit",
            app="Chrome",
            context_key="github.com",
            text="memex repository",
            payload={
                "url": url + "?utm_source=newsletter#readme",
                "title": "memex repository",
                "domain": "github.com",
            },
        ),
        event(
            2,
            1000,
            "browser",
            "page_visit",
            app="Chrome",
            context_key="github.com",
            text="memex repository",
            payload={
                "url": url + "#top",
                "title": "memex repository",
                "domain": "github.com",
            },
        ),
        event(
            3,
            2000,
            "browser",
            "page_content",
            app="Chrome",
            context_key="github.com",
            text=(
                "Cookie policy\n"
                "Sign in\n"
                "Actual useful paragraph.\n"
                "Actual useful paragraph.\n"
                "\n"
                "short\n"
                "nav\n"
                "nav\n"
                "Another important sentence with 2024 data.\n"
            ),
            payload={"url": url, "title": "memex repository", "domain": "github.com"},
        ),
        event(
            4,
            3000,
            "browser",
            "page_visit",
            app="Chrome",
            text="New Tab",
            payload={"url": "chrome://newtab", "title": "New Tab"},
        ),
        event(
            5,
            4000,
            "browser",
            "page_visit",
            app="Chrome",
            text="Authorize",
            payload={
                "url": "https://auth.example.com/oauth/authorize?client_id=1",
                "title": "Authorize",
            },
        ),
        event(
            6,
            5000,
            "browser",
            "page_visit",
            app="Chrome",
            text="blank",
            payload={"url": "about:blank", "title": "blank"},
        ),
        event(
            7,
            6000,
            "browser",
            "page_visit",
            app="Chrome",
            context_key="docs.python.org",
            text="re — Regular expression operations",
            payload={
                "url": "https://docs.python.org/3/library/re.html",
                "title": "re — Regular expression operations",
                "domain": "docs.python.org",
            },
        ),
    ]
    chunk = Compactor().compact_chunk(events)
    prompt = chunk.prompt_text

    assert prompt.count("- github.com") == 1
    assert "2 visits" in prompt
    assert "utm_source" not in prompt
    assert "newtab" not in prompt
    assert "oauth" not in prompt
    assert "about:blank" not in prompt
    assert "Cookie policy" not in prompt
    assert "Sign in" not in prompt
    assert prompt.count("Actual useful paragraph.") == 1
    assert "Another important sentence with 2024 data." in prompt
    assert "docs.python.org" in prompt
    assert chunk.stats.folded_noise_events >= 3
    assert chunk.has_signal is True


def test_clean_page_content_removes_boilerplate_and_caps_length() -> None:
    text = (
        "Cookie policy\n"
        "Sign in\n"
        "A real sentence.\n"
        "A real sentence.\n"
        "\n"
        "nav\n"
        "nav\n"
        "© 2024 Acme\n"
        "Another real sentence with 42 numbers.\n"
    )
    cleaned = _clean_page_content(text, 500)
    assert "Cookie" not in cleaned
    assert "Sign in" not in cleaned
    assert "©" not in cleaned
    assert cleaned.count("A real sentence.") == 1
    assert "Another real sentence" in cleaned

    capped = _clean_page_content("word " * 200, 50)
    assert len(capped) <= 50


# ----------------------------------------------------------------- terminal
def test_terminal_filters_navigation_and_folds_repeats() -> None:
    events = [
        event(1, 0, "terminal", "cmd_exec", text="ls", payload={"command": "ls"}),
        event(2, 1, "terminal", "cmd_exec", text="cd src", payload={"command": "cd src"}),
        event(3, 2, "terminal", "cmd_exec", text="pwd", payload={"command": "pwd"}),
        event(
            4,
            3,
            "terminal",
            "cmd_exec",
            text="echo hello",
            payload={"command": "echo hello"},
        ),
        event(
            5,
            4,
            "terminal",
            "cmd_exec",
            text="ls | grep memex",
            payload={"command": "ls | grep memex", "exit_code": 0},
        ),
        event(
            6,
            5,
            "terminal",
            "cmd_exec",
            text="pytest -q",
            payload={"command": "pytest -q", "exit_code": 0},
        ),
        event(
            7,
            6,
            "terminal",
            "cmd_exec",
            text="pytest -q",
            payload={"command": "pytest -q", "exit_code": 0},
        ),
        event(
            8,
            7,
            "terminal",
            "cmd_exec",
            text="pytest -q",
            payload={"command": "pytest -q", "exit_code": 0},
        ),
        event(
            9,
            8,
            "terminal",
            "cmd_exec",
            text="git status",
            payload={"command": "git status", "exit_code": 0},
        ),
        event(
            10,
            9,
            "terminal",
            "cmd_exec",
            text="git status",
            payload={"command": "git status", "exit_code": 0},
        ),
    ]
    chunk = Compactor().compact_chunk(events)
    lines = chunk.prompt_text.splitlines()

    assert "$ pytest -q (x3, last exit=0)" in lines
    assert "$ ls | grep memex" in lines
    assert lines.count("$ git status") == 2
    assert "$ ls" not in lines
    assert "$ cd src" not in lines
    assert "$ pwd" not in lines
    assert "$ echo hello" not in lines
    assert chunk.stats.folded_noise_events >= 4


def test_terminal_preserves_failing_and_same_base_commands() -> None:
    failing = [
        event(
            1,
            0,
            "terminal",
            "cmd_exec",
            text="pytest tests",
            payload={"command": "pytest tests", "exit_code": 1},
        ),
        event(
            2,
            1000,
            "terminal",
            "cmd_exec",
            text="pytest tests",
            payload={"command": "pytest tests", "exit_code": 1},
        ),
    ]
    chunk = Compactor().compact_chunk(failing)
    assert chunk.prompt_text.count("[exit=1]") == 2
    assert "(x2" not in chunk.prompt_text

    same_base = Compactor().compact_chunk(
        [
            event(
                3,
                0,
                "terminal",
                "cmd_exec",
                text="pytest tests/a",
                payload={"command": "pytest tests/a", "exit_code": 0},
            ),
            event(
                4,
                1000,
                "terminal",
                "cmd_exec",
                text="pytest tests/b",
                payload={"command": "pytest tests/b", "exit_code": 0},
            ),
        ]
    )
    assert "$ pytest tests/a (x2, last exit=0)" in same_base.prompt_text


def test_git_duplicates_are_preserved() -> None:
    events = [
        event(
            i,
            i * 1000,
            "terminal",
            "cmd_exec",
            text="git push origin main",
            payload={"command": "git push origin main", "exit_code": 0},
        )
        for i in range(3)
    ]
    chunk = Compactor().compact_chunk(events)
    assert chunk.prompt_text.count("$ git push origin main") == 3
    assert "(x3" not in chunk.prompt_text


# ---------------------------------------------------------------- clipboard
def test_clipboard_drops_small_duplicates_and_folded_items() -> None:
    long_copy = "this copied text is much too long for the limit"
    events = [
        event(
            1,
            0,
            "terminal",
            "cmd_exec",
            text='git commit -m "unique message"',
            payload={"command": 'git commit -m "unique message"', "exit_code": 0},
        ),
        event(
            2,
            1000,
            "browser",
            "page_visit",
            text="Memex Roadmap",
            payload={
                "url": "https://example.com/roadmap",
                "title": "Memex Roadmap",
                "domain": "example.com",
            },
        ),
        event(3, 2000, "clipboard", "clipboard_copy", text="unique message"),
        event(4, 3000, "clipboard", "clipboard_copy", text="memex roadmap"),
        event(5, 4000, "clipboard", "clipboard_copy", text="real note here"),
        event(6, 5000, "clipboard", "clipboard_copy", text="real note here"),
        event(7, 6000, "clipboard", "clipboard_copy", text="abc"),
        event(8, 7000, "clipboard", "clipboard_copy", text="   "),
        event(9, 8000, "clipboard", "clipboard_copy", text=long_copy),
    ]
    config = CompactionConfig.from_dict(
        {"min_clipboard_chars": 4, "max_clipboard_chars": 20}
    )
    chunk = Compactor(config=config).compact_chunk(events)
    prompt = chunk.prompt_text

    assert "## Clipboard Snippets" in prompt
    assert "real note here" in prompt
    assert prompt.count("real note here") == 1
    assert long_copy not in prompt
    assert "this copied text is" in prompt
    # "unique message" only survives inside the terminal command.
    assert prompt.count("unique message") == 1
    assert chunk.stats.folded_noise_events >= 4


# ----------------------------------------------------------------------- IM
def test_im_strips_chrome_deduplicates_and_groups() -> None:
    events = [
        event(
            1,
            0,
            "im",
            "screen_ocr",
            app="Feishu",
            text=(
                "Messages\n"
                "Search\n"
                "10:30\n"
                "99+\n"
                "Alice: Can we ship the compaction pipeline?\n"
                "Alice: Can we ship the compaction pipeline?\n"
                "Bob: Yes, tests are green.\n"
                "ab\n"
            ),
            payload={"app_name": "Feishu", "window_title": "Product"},
        ),
        event(
            2,
            30_000,
            "im",
            "screen_ocr",
            app="Feishu",
            text=(
                "消息\n"
                "昨天 09:15\n"
                "Bob: Yes, tests are green!\n"
                "置顶\n"
            ),
            payload={"app_name": "Feishu", "window_title": "Product"},
        ),
        event(
            3,
            60_000,
            "im",
            "screen_ocr",
            app="Slack",
            text=(
                "Channels\n"
                "Direct messages\n"
                "Carol: API design looks fine\n"
            ),
            payload={"app_name": "Slack", "window_title": "Engineering"},
        ),
    ]
    chunk = Compactor().compact_chunk(events)
    prompt = chunk.prompt_text

    assert "## IM Conversations" in prompt
    assert "[Feishu · Product]" in prompt
    assert "[Slack · Engineering]" in prompt
    assert prompt.count("Can we ship the compaction pipeline?") == 1
    assert prompt.count("tests are green") == 1
    assert "Carol: API design looks fine" in prompt

    for chrome in (
        "Messages",
        "Search",
        "10:30",
        "99+",
        "消息",
        "置顶",
        "Channels",
        "Direct messages",
        "昨天 09:15",
    ):
        assert chrome not in prompt
    assert chunk.stats.kept_items >= 3


def test_im_group_length_is_capped() -> None:
    long_message = "This is a very long unique message that will be truncated"
    config = CompactionConfig.from_dict({"max_im_group_chars": 15})
    chunk = Compactor(config=config).compact_chunk(
        [
            event(
                1,
                0,
                "im",
                "screen_ocr",
                app="Feishu",
                text=long_message,
                payload={"app_name": "Feishu", "window_title": "Product"},
            )
        ]
    )
    assert long_message not in chunk.prompt_text
    assert "This is a very…" in chunk.prompt_text


# ----------------------------------------------------------------- packing
def _rich_events() -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for i in range(12):
        events.append(
            event(
                i + 1,
                i * 1000,
                "terminal",
                "cmd_exec",
                text=f"tool{i} --long-flag value-{i} extra payload text",
                payload={
                    "command": f"tool{i} --long-flag value-{i} extra payload text",
                    "exit_code": 0,
                },
            )
        )
    for i in range(8):
        events.append(
            event(
                100 + i,
                i * 1000,
                "clipboard",
                "clipboard_copy",
                text=f"clipboard snippet {i} " + "copy " * 30,
            )
        )
    for i in range(8):
        events.append(
            event(
                200 + i,
                i * 1000,
                "im",
                "screen_ocr",
                app="Feishu",
                text=f"Person {i}: message {i} " + "discussion " * 25,
                payload={"app_name": "Feishu", "window_title": "Product"},
            )
        )
    for i in range(6):
        events.append(
            event(
                300 + i,
                i * 1000,
                "browser",
                "page_content",
                app="Chrome",
                text=f"Useful paragraph {i} " + "content " * 40,
                payload={
                    "url": f"https://example.com/page-{i}",
                    "title": f"Page {i}",
                    "domain": "example.com",
                },
            )
        )
    return events


def test_token_budget_trims_lower_priority_sections() -> None:
    events = _rich_events()
    spans = [span(0, 50 * 60, context_key="memex")]
    config = CompactionConfig.from_dict(
        {
            "max_token_budget": 150,
            "max_page_content_chars": 300,
            "max_im_group_chars": 500,
            "max_clipboard_chars": 200,
        }
    )
    chunk = Compactor(config=config).compact_chunk(events, spans)

    assert chunk.stats.estimated_tokens <= 150
    assert estimate_tokens(chunk.prompt_text) <= 150
    assert chunk.stats.compacted_chars == len(chunk.prompt_text)
    assert "## Focus Summary" in chunk.prompt_text
    assert "iTerm2 50m" in chunk.prompt_text
    # Clipboard is the lowest-priority section and is trimmed first.
    assert "## Clipboard Snippets" not in chunk.prompt_text
    assert chunk.stats.compression_ratio > 0.0


def test_generous_budget_keeps_every_section() -> None:
    chunk = Compactor(
        config=CompactionConfig.from_dict({"max_token_budget": 20_000})
    ).compact_chunk(_rich_events(), [span(0, 50 * 60, context_key="memex")])
    for header in (
        "## Focus Summary",
        "## IM Conversations",
        "## Terminal Activity",
        "## Browser Research",
        "## Clipboard Snippets",
    ):
        assert header in chunk.prompt_text


# ------------------------------------------------------------------- stats
def test_stats_are_accurate_and_serializable() -> None:
    events = [
        event(
            1,
            0,
            "terminal",
            "cmd_exec",
            text="pytest -q",
            payload={"command": "pytest -q", "exit_code": 0},
        ),
        event(2, 1000, "clipboard", "clipboard_copy", text="a clipboard note"),
        event(
            3,
            2000,
            "browser",
            "page_visit",
            app="Chrome",
            text="Example",
            payload={
                "url": "https://example.com",
                "title": "Example",
                "domain": "example.com",
            },
        ),
        event(
            4,
            3000,
            "im",
            "screen_ocr",
            app="Feishu",
            text="Alice: hello there",
            payload={"app_name": "Feishu", "window_title": "Product"},
        ),
        event(
            5,
            4000,
            "system",
            "app_focus",
            app="loginwindow",
            text="login",
        ),
    ]
    chunk = Compactor().compact_chunk(events, [span(0, 90, context_key="memex")])
    stats = chunk.stats
    data = stats.to_dict()

    assert stats.raw_events == 5
    assert stats.excluded_events == 1
    assert stats.folded_app_focus == 0
    assert stats.kept_items > 0
    assert stats.raw_chars > 0
    assert stats.compacted_chars == len(chunk.prompt_text)
    assert stats.estimated_tokens == estimate_tokens(chunk.prompt_text)
    expected_ratio = max(0.0, min(1.0, 1.0 - stats.compacted_chars / stats.raw_chars))
    assert stats.compression_ratio == pytest.approx(expected_ratio, abs=1e-4)
    assert 0.0 <= stats.compression_ratio <= 1.0
    assert set(data) == {
        "raw_events",
        "excluded_events",
        "folded_app_focus",
        "folded_noise_events",
        "redactions",
        "kept_items",
        "raw_chars",
        "compacted_chars",
        "estimated_tokens",
        "compression_ratio",
    }
    assert CompactionStats().to_dict()["compression_ratio"] == 0.0


# ------------------------------------------------------------ bounds/project
def test_chunk_bounds_and_project_inference() -> None:
    events = [
        event(
            1,
            0,
            "terminal",
            "cmd_exec",
            app="zsh",
            context_key="memex",
            text="pytest",
            payload={"command": "pytest", "git_repo": "memex"},
        ),
        event(
            2,
            5000,
            "terminal",
            "cmd_exec",
            app="zsh",
            context_key="memex",
            text="git status",
            payload={"command": "git status", "git_repo": "memex"},
        ),
    ]
    chunk = Compactor().compact_chunk(events)
    assert chunk.start_ts == BASE_TS
    assert chunk.end_ts == BASE_TS + 5000
    assert chunk.project == "memex"
    assert chunk.source_event_ids == [1, 2]

    explicit = Compactor().compact_chunk(events, project="other")
    assert explicit.project == "other"


def test_spans_only_chunk_uses_span_bounds_and_context() -> None:
    chunk = Compactor().compact_chunk(
        [], [span(10, 120, context_key="memex", window_title="memex — zsh")]
    )
    assert chunk.start_ts == BASE_TS + 10_000
    assert chunk.end_ts == BASE_TS + 130_000
    assert chunk.project == "memex"
    assert chunk.source_event_ids == []
    assert "iTerm2 2m (memex)" in chunk.focus_summary
    assert chunk.has_signal is True


def test_infer_project_prefers_payload_then_terminal_context() -> None:
    assert (
        Compactor()
        .compact_chunk(
            [
                event(
                    1,
                    0,
                    "browser",
                    "page_visit",
                    payload={"url": "https://example.com"},
                ),
                event(
                    2,
                    1000,
                    "terminal",
                    "cmd_exec",
                    context_key="fallback",
                    payload={"command": "pytest"},
                ),
            ]
        )
        .project
        == "fallback"
    )