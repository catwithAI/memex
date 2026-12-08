from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

import memex.cli as cli_module
from memex import scheduler as scheduler_module
from memex.cli import build_parser, main
from memex.memory_store import MemoryStore
from memex.util import now_ms

from conftest import BASE_TS


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


@pytest.fixture
def cli_env(seeded_raw, monkeypatch):
    monkeypatch.setenv("MEMEX_DATA_DIR", str(seeded_raw.path.parent))
    monkeypatch.setenv("MEMEX_SUMMARIZER", "heuristic")
    return seeded_raw


def test_parser_requires_subcommand() -> None:
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args([])


def test_status_human(cli_env, capsys) -> None:
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Memex status" in out
    assert "events        : 7" in out
    assert "activity spans: 3" in out
    assert "media frames  : 1" in out


def test_status_json(cli_env, capsys) -> None:
    assert main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["events"] == 7
    assert payload["spans"] == 3
    assert payload["memory_db_exists"] is False


def test_status_shows_media_frame_breakdown(cli_env, capsys) -> None:
    cli_env.add_media(BASE_TS + 1000, ocr_status="done")
    cli_env.add_media(BASE_TS + 2000, ocr_status="failed")
    cli_env.add_media(BASE_TS + 3000, ocr_status="pending", expired=1)

    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "media frames  : 4 (pending 2, done 1, failed 1, expired 1)" in out

    assert main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["media_frames"] == 4
    assert payload["media_frames_by_status"] == {
        "pending": 2,
        "done": 1,
        "failed": 1,
        "expired": 1,
    }


def test_ocr_flush_posts_to_daemon(cli_env, monkeypatch, capsys) -> None:
    calls = []

    def fake_urlopen(request, timeout=None):
        calls.append((request, timeout))
        return _FakeResponse(b'{"processed": 3}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("MEMEX_HTTP_PORT", "42111")

    assert main(["ocr-flush"]) == 0
    assert json.loads(capsys.readouterr().out) == {"processed": 3}

    assert len(calls) == 1
    request, timeout = calls[0]
    assert request.get_method() == "POST"
    assert request.full_url == "http://127.0.0.1:42111/v1/ocr/flush"
    assert timeout == 5.0


def test_ocr_flush_port_flag_overrides_env(cli_env, monkeypatch, capsys) -> None:
    urls = []

    def fake_urlopen(request, timeout=None):
        urls.append(request.full_url)
        return _FakeResponse(b'{"processed": 0}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("MEMEX_HTTP_PORT", "42111")

    assert main(["ocr-flush", "--port", "43999"]) == 0
    assert json.loads(capsys.readouterr().out) == {"processed": 0}
    assert urls == ["http://127.0.0.1:43999/v1/ocr/flush"]


def test_ocr_flush_reports_unreachable_daemon(cli_env, monkeypatch, capsys) -> None:
    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    assert main(["ocr-flush"]) == 1
    err = capsys.readouterr().err
    assert "daemon unreachable" in err
    assert "http://127.0.0.1:41937/v1/ocr/flush" in err
    assert "connection refused" in err


def test_timeline_human_and_json(cli_env, capsys) -> None:
    assert main(["timeline", "--hours", "100000"]) == 0
    out = capsys.readouterr().out
    assert "Timeline" in out
    assert "Terminal" in out
    assert "Chrome" in out

    assert main(["timeline", "--hours", "100000", "--json", "--limit", "2"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 2
    assert [s["app_name"] for s in payload["spans"]] == ["Chrome", "Slack"]


def test_timeline_empty_window(cli_env, capsys) -> None:
    assert main(["timeline", "--hours", "1"]) == 0
    out = capsys.readouterr().out
    assert "no activity recorded" in out


def test_search_human_and_json(cli_env, capsys) -> None:
    assert main(["search", "pytest"]) == 0
    out = capsys.readouterr().out
    assert "1 result(s)" in out
    assert "pytest" in out

    assert main(["search", "git", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload) == 1
    assert payload[0]["payload"]["command"] == "git status"

    assert main(["search", "memex", "--source", "browser", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload) == 1
    assert payload[0]["source"] == "browser"


def test_search_missing_query_exits(cli_env) -> None:
    with pytest.raises(SystemExit):
        main(["search"])


def test_stats_human_and_json(cli_env, capsys) -> None:
    assert main(["stats", "--hours", "100000"]) == 0
    out = capsys.readouterr().out
    assert "Behavior stats" in out
    assert "Terminal" in out
    assert "top commands" in out
    assert "top domains" in out

    assert main(
        ["stats", "--hours", "100000", "--group-by", "context", "--json"]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["group_by"] == "context"
    keys = {g["key"] for g in payload["groups"]}
    assert {"memex", "github.com", "acme"} <= keys


def test_digest_dry_run_then_run_is_idempotent(cli_env, capsys) -> None:
    assert main(["digest", "--dry-run", "--json"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["dry_run"] is True
    assert dry["events_scanned"] == 7
    assert dry["chunks"] == 2
    assert dry["sessions_created"] == 0
    assert dry["cursor_after"] == 0
    assert not (Path(cli_env.path.parent) / "memory.db").exists()

    assert main(["digest", "--json"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["sessions_created"] == 2
    assert first["patterns_written"] == 2
    assert first["cursor_after"] == 7

    assert main(["digest", "--json"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["events_scanned"] == 0
    assert second["sessions_created"] == 0

    assert main(["status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["memory_db_exists"] is True
    assert status["memory"]["sessions"] == 2


def test_digest_human_output(cli_env, capsys) -> None:
    assert main(["digest", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Memex dry run" in out
    assert "summarizer: heuristic" in out
    assert "preview:" in out


def test_status_without_raw_db(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("MEMEX_DATA_DIR", str(tmp_path / "empty"))
    assert main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["exists"] is False
    assert payload["events"] == 0

    assert main(["search", "anything", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []

    assert main(["timeline", "--hours", "1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 0


# ----------------------------------------------------------- Phase 3 wiring
def test_status_reports_cursors_and_latest_digest_run(cli_env, capsys) -> None:
    assert main(["digest", "--json"]) == 0
    capsys.readouterr()

    store = MemoryStore(Path(cli_env.path.parent) / "memory.db")
    try:
        store.set_cursor("l2_sessions", 2)
    finally:
        store.close()

    assert main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["cursors"] == {"events": 7, "l2_sessions": 2}
    assert payload["l1_cursor"] == 7
    assert payload["l2_cursor"] == 2
    assert len(payload["recent_digest_runs"]) == 1
    latest = payload["latest_digest_run"]
    assert latest["run_type"] == "l1"
    assert latest["status"] == "ok"
    assert latest["raw_chars"] > 0
    assert latest["compacted_chars"] <= latest["raw_chars"]

    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "cursors       : L1 events 7, L2 l2_sessions 2" in out
    assert "last digest   : L1 ok" in out
    assert "raw_chars" in out
    assert "compacted_chars" in out


def test_status_without_memory_db_has_empty_digestion_state(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("MEMEX_DATA_DIR", str(tmp_path / "empty"))

    assert main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["memory_db_exists"] is False
    assert payload["cursors"] == {"events": 0, "l2_sessions": 0}
    assert payload["latest_digest_run"] is None
    assert payload["recent_digest_runs"] == []

    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "cursors       : L1 events 0, L2 l2_sessions 0" in out
    assert "last digest   : none yet" in out


def test_digest_show_compaction_and_settle_minutes(cli_env, capsys) -> None:
    assert main(["digest", "--dry-run", "--show-compaction", "--settle-minutes", "0"]) == 0
    out = capsys.readouterr().out
    assert "compression  : raw_chars" in out
    assert "compacted_chars" in out
    assert "% saved" in out
    assert "compaction   :" in out
    assert "raw_events:" in out
    assert "excluded:" in out
    assert "folded_app_focus:" in out
    assert "redactions:" in out
    assert "compression_ratio:" in out
    assert "estimated_tokens:" in out
    assert "prompt_preview:" in out

    assert main(["digest", "--dry-run", "--json", "--settle-minutes", "0"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["chunks"] == 2
    assert payload["raw_chars"] > 0
    assert payload["compacted_chars"] > 0
    assert 0.0 <= payload["compression_ratio"] <= 1.0
    assert len(payload["compaction"]) == 2
    entry = payload["compaction"][0]
    assert entry["prompt_preview"]
    assert {
        "raw_events",
        "excluded_events",
        "folded_app_focus",
        "redactions",
        "raw_chars",
        "compacted_chars",
        "estimated_tokens",
        "compression_ratio",
    } <= set(entry["stats"])


def test_digest_settle_window_holds_recent_events(cli_env, capsys) -> None:
    cli_env.add_event(
        now_ms(),
        "terminal",
        "cmd_exec",
        app="zsh",
        context_key="memex",
        text_content="fresh command [cwd=/Users/thoma/self_codes/memex exit=0]",
        payload={"command": "fresh command", "git_repo": "memex"},
    )

    assert main(["digest", "--dry-run", "--json", "--settle-minutes", "10"]) == 0
    held = json.loads(capsys.readouterr().out)
    assert held["events_scanned"] == 8
    assert held["unsettled_chunks"] == 1
    assert held["chunks"] == 2

    assert main(["digest", "--dry-run", "--json", "--settle-minutes", "0"]) == 0
    settled = json.loads(capsys.readouterr().out)
    assert settled["unsettled_chunks"] == 0
    assert settled["chunks"] == 3


def test_digest_profile_flag_is_forwarded(cli_env, monkeypatch, capsys) -> None:
    captured: dict[str, object] = {}

    class FakeDigestWorker:
        def __init__(self, **kwargs: object) -> None:
            self.memory = SimpleNamespace(close=lambda: None)

        def run(self, **kwargs: object) -> SimpleNamespace:
            captured.update(kwargs)
            return SimpleNamespace(
                dry_run=True,
                summarizer="fake",
                status="ok",
                error="",
                cursor_before=0,
                cursor_after=0,
                events_scanned=1,
                chunks=1,
                unsettled_chunks=0,
                skipped_empty_chunks=0,
                sessions_created=0,
                patterns_written=0,
                raw_chars=100,
                compacted_chars=40,
                compression_ratio=0.6,
                prompt_tokens=10,
                completion_tokens=5,
                model_used="fast-model",
                summaries=[],
                compaction=[
                    {
                        "start_ts": BASE_TS,
                        "end_ts": BASE_TS + 60_000,
                        "project": "memex",
                        "has_signal": True,
                        "stats": {
                            "raw_events": 2,
                            "excluded_events": 0,
                            "folded_app_focus": 1,
                            "redactions": 0,
                            "raw_chars": 100,
                            "compacted_chars": 40,
                            "estimated_tokens": 12,
                            "compression_ratio": 0.6,
                        },
                        "prompt_preview": "hello compacted prompt",
                    }
                ],
            )

    monkeypatch.setattr(cli_module, "DigestWorker", FakeDigestWorker)

    assert (
        main(
            [
                "digest",
                "--dry-run",
                "--profile",
                "fast",
                "--settle-minutes",
                "3",
                "--show-compaction",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert captured["dry_run"] is True
    assert captured["profile_override"] == "fast"
    assert captured["settle_minutes"] == 3
    assert "compression  : raw_chars 100 -> compacted_chars 40 (ratio 60.0% saved)" in out
    assert "15 tokens (prompt 10, completion 5)" in out
    assert "model fast-model" in out
    assert "prompt_preview: hello compacted prompt" in out


def test_consolidate_dry_run_without_memory_db(cli_env, capsys) -> None:
    assert main(["consolidate", "--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["status"] == "ok"
    assert payload["sessions_processed"] == 0
    assert not (Path(cli_env.path.parent) / "memory.db").exists()

    assert main(["consolidate", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Memex dry run (status: ok)" in out
    assert "sessions     : 0 processed" in out
    assert "memories     : +0 added, 0 updated, 0 deprecated, 0 skipped" in out


def test_consolidate_flags_forwarded_and_output(cli_env, monkeypatch, capsys) -> None:
    captured: dict[str, object] = {}

    class FakeConsolidationWorker:
        def __init__(self, **kwargs: object) -> None:
            captured["init"] = kwargs

        def run(self, **kwargs: object) -> SimpleNamespace:
            captured.update(kwargs)
            return SimpleNamespace(
                dry_run=True,
                status="ok",
                error="",
                cursor_before=0,
                cursor_after=2,
                sessions_processed=2,
                memories_added=1,
                memories_updated=1,
                memories_deprecated=1,
                memories_skipped=0,
                patterns_written=1,
                daily_digest={"title": "Daily 2023-11-14"},
                prompt_tokens=300,
                completion_tokens=80,
                model_used="strong-model",
                memory_operations=[
                    {"op": "add", "category": "person", "key": "alice"},
                    {"op": "update", "category": "project", "key": "memex"},
                ],
            )

    monkeypatch.setattr(cli_module, "ConsolidationWorker", FakeConsolidationWorker)

    assert (
        main(["consolidate", "--dry-run", "--limit", "5", "--profile", "strong"])
        == 0
    )
    out = capsys.readouterr().out
    assert captured["dry_run"] is True
    assert captured["limit"] == 5
    assert captured["profile_override"] == "strong"
    assert "Memex dry run (status: ok)" in out
    assert "sessions     : 2 processed" in out
    assert "memories     : +1 added, 1 updated, 1 deprecated, 0 skipped" in out
    assert "daily digest : Daily 2023-11-14" in out
    assert "380 tokens (prompt 300, completion 80)" in out
    assert "model strong-model" in out
    assert "operations:" in out
    assert "- add person/alice" in out


def test_consolidate_json_output(cli_env, monkeypatch, capsys) -> None:
    class FakeConsolidationWorker:
        def __init__(self, **kwargs: object) -> None:
            pass

        def run(self, **kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(
                as_dict=lambda: {
                    "dry_run": True,
                    "status": "ok",
                    "sessions_processed": 0,
                }
            )

    monkeypatch.setattr(cli_module, "ConsolidationWorker", FakeConsolidationWorker)

    assert main(["consolidate", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "dry_run": True,
        "status": "ok",
        "sessions_processed": 0,
    }


def test_schedule_install_status_uninstall(
    cli_env, tmp_path: Path, monkeypatch, capsys
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (Path(cli_env.path.parent) / "config.json").write_text(
        json.dumps(
            {
                "digestion": {
                    "l1_interval_sec": 120,
                    "l2_hour": 7,
                    "l2_minute": 5,
                }
            }
        ),
        encoding="utf-8",
    )

    def fake_run(argv, **kwargs):
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(scheduler_module.subprocess, "run", fake_run)

    assert main(["schedule", "install", "--json"]) == 0
    installed = json.loads(capsys.readouterr().out)
    assert installed["installed"] is True
    assert installed["loaded"] is True
    assert installed["interval_sec"] == 120
    assert installed["l2_hour"] == 7
    assert installed["l2_minute"] == 5
    assert set(installed["loaded_labels"]) == {
        scheduler_module.L1_LABEL,
        scheduler_module.L2_LABEL,
    }
    assert Path(installed["l1_path"]).exists()
    assert Path(installed["l2_path"]).exists()
    assert str(home / "Library" / "LaunchAgents") in installed["launch_agents_dir"]

    assert main(["schedule", "install"]) == 0
    out = capsys.readouterr().out
    assert "Memex schedule install" in out
    assert scheduler_module.L1_LABEL in out
    assert scheduler_module.L2_LABEL in out
    assert "every 120s" in out
    assert "daily at 07:05" in out
    assert "(loaded)" in out

    assert main(["schedule", "status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["installed"] is True
    assert status["l1"]["cadence"] == "every 120s"
    assert status["l2"]["cadence"] == "daily at 07:05"
    assert status["l1"]["path"].endswith(f"{scheduler_module.L1_LABEL}.plist")

    assert main(["schedule", "status"]) == 0
    out = capsys.readouterr().out
    assert "Memex schedule status" in out
    assert "installed, loaded" in out
    assert "every 120s" in out
    assert "daily at 07:05" in out

    assert main(["schedule", "uninstall", "--json"]) == 0
    removed = json.loads(capsys.readouterr().out)
    assert len(removed["removed"]) == 2
    assert removed["installed"] is False
    assert not Path(installed["l1_path"]).exists()
    assert not Path(installed["l2_path"]).exists()

    assert main(["schedule", "install"]) == 0
    capsys.readouterr()
    assert main(["schedule", "uninstall"]) == 0
    out = capsys.readouterr().out
    assert "Memex schedule uninstall" in out
    assert "removed       : 2 plist(s)" in out


def test_schedule_status_before_install(
    cli_env, tmp_path: Path, monkeypatch, capsys
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    def fake_run(argv, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="not loaded")

    monkeypatch.setattr(scheduler_module.subprocess, "run", fake_run)

    assert main(["schedule", "status"]) == 0
    out = capsys.readouterr().out
    assert "Memex schedule status" in out
    assert "missing, not loaded" in out