from __future__ import annotations

import json
from pathlib import Path

import pytest

from memex.cli import build_parser, main

from conftest import BASE_TS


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