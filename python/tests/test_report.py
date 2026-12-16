"""Tests for optional L2 HTML daily report configuration, rendering and triggers."""

from __future__ import annotations

import json
import sqlite3
import warnings
from pathlib import Path
from typing import Any

import pytest

from memex.config import (
    DailyReportConfig,
    DigestionConfig,
    load_daily_report_config,
    load_digestion_config,
)
from memex.llm import LLMResponse, LLMUsage
from memex.memory_store import MemoryStore
from memex.raw_store import RawStore
from memex.report import render_daily_report, write_daily_report
from memex.util import now_ms
from memex.worker import ConsolidationWorker, DEFAULT_CURSOR_NAME, MS_PER_DAY


class _StubRouter:
    def __init__(self, parsed_json: dict[str, Any] | None = None, *, fail: bool = False) -> None:
        self.parsed_json = parsed_json or {}
        self.fail = fail
        self.calls: int = 0
        self.last_user_prompt: str = ""

    def available_profiles(self, tier: str) -> list[str]:
        return ["stub"]

    def complete_json(
        self,
        *,
        tier: str,
        system_prompt: str,
        user_prompt: str,
        profile_override: str | None = None,
    ) -> LLMResponse:
        self.calls += 1
        self.last_user_prompt = user_prompt
        if self.fail:
            raise RuntimeError("upstream 503")
        return LLMResponse(
            profile_name="stub",
            model="stub-l2-model",
            content=json.dumps(self.parsed_json, ensure_ascii=False),
            parsed_json=self.parsed_json,
            usage=LLMUsage(prompt_tokens=120, completion_tokens=80),
        )


def _seed_session(memory: MemoryStore, *, ts: int = 1765180800000) -> int:
    return memory.insert_session(
        start_ts=ts,
        end_ts=ts + 1800_000,
        title="完成 Phase 3 L2 日报设计",
        summary="设计并落地了 L2 后的可选 HTML 日报。",
        project="memex",
        people=["Alice"],
        decisions=["复用 L2 输出的 narrative 字段"],
        open_questions=["是否需要增加周报"],
        source_event_ids=[1, 2],
    )


# ------------------------------------------------------------------ config
def test_load_daily_report_config_defaults_disabled() -> None:
    cfg = load_daily_report_config({})
    assert cfg.enabled is False
    assert cfg.output_dir is None
    assert cfg.template_path is None


def test_load_daily_report_config_boolean_shorthand() -> None:
    assert load_daily_report_config({"daily_report": True}).enabled is True
    assert load_daily_report_config({"daily_report": False}).enabled is False


def test_load_daily_report_config_object_expands_paths(tmp_path: Path) -> None:
    cfg = load_daily_report_config(
        {
            "daily_report": {
                "enabled": "true",
                "output_dir": str(tmp_path / "out"),
                "template_path": str(tmp_path / "tpl.html"),
            }
        }
    )
    assert cfg.enabled is True
    assert cfg.output_dir == tmp_path / "out"
    assert cfg.template_path == tmp_path / "tpl.html"


# ------------------------------------------------------------------ renderer
def test_render_daily_report_builtin_template_and_xss_escaping() -> None:
    html_out = render_daily_report(
        date_label="2026-12-08",
        daily_digest={
            "title": "开发 <script>alert(1)</script> 日报",
            "summary": "今天推进了 Memex 日报功能。",
            "narrative": "第一段回顾。\n\n第二段总结 <b>重点</b>。",
            "highlights": ["完成自定义模板支持"],
            "open_questions": ["是否增加周报？"],
        },
        sessions=[
            {
                "id": 1,
                "start_ts": 1765180800000,
                "end_ts": 1765182600000,
                "project": "memex",
                "title": "实现 report.py",
                "summary": "零依赖单文件渲染",
                "decisions": ["使用 {{placeholder}} 语法"],
            }
        ],
        memory_operations=[
            {
                "op": "add",
                "category": "decision",
                "key": "report-template",
                "content": "支持自定义 HTML 模板路径",
            }
        ],
        behavior_stats={
            "active_duration_sec": 5400,
            "groups": [
                {"key": "com.apple.loginwindow", "name": "loginwindow", "duration_sec": 3600, "share": 0.5},
                {"key": "com.todesktop.cursor", "name": "Cursor", "duration_sec": 3600, "share": 0.5},
            ],
        },
        model_used="deepseek-v4.1-flash",
    )

    assert "<!DOCTYPE html>" in html_out
    assert "<script>alert(1)</script>" not in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out
    assert '<p class="story-text">第一段回顾。</p>' in html_out
    assert "&lt;b&gt;重点&lt;/b&gt;" in html_out
    assert "1h 30m" in html_out
    assert "Cursor" in html_out
    assert "loginwindow" not in html_out
    assert "deepseek-v4.1-flash" in html_out


def test_render_daily_report_splits_narrative_list_and_long_summary() -> None:
    html_list = render_daily_report(
        date_label="2026-12-08",
        daily_digest={
            "title": "按条展示",
            "summary": "一句总览。",
            "narrative": ["完成了 A 功能。", "排查了 B 的超时问题。"],
        },
        sessions=[],
    )
    assert '<span class="story-idx">01</span>' in html_list
    assert '<span class="story-idx">02</span>' in html_list
    assert "完成了 A 功能。" in html_list
    assert "排查了 B 的超时问题。" in html_list

    # Long single-paragraph summary without explicit narrative is split into items.
    long_summary = (
        "上午完成了 Memex 的隐私脱敏与五层压缩管线测试验证，压缩率达到 94.9%。"
        "下午排查了雷霆 V30 接口调用超时问题，最终定位为代理配置异常。"
        "晚上整理了 Box Control 的预检清单并提交了 PR。"
    )
    html_split = render_daily_report(
        date_label="2026-12-08",
        daily_digest={"title": "长句拆分", "summary": long_summary},
        sessions=[],
    )
    assert '<span class="story-idx">01</span>' in html_split
    assert '<span class="story-idx">02</span>' in html_split
    assert '<span class="story-idx">03</span>' in html_split


def test_render_daily_report_custom_template_and_report_json(tmp_path: Path) -> None:
    tpl = tmp_path / "custom.html"
    tpl.write_text(
        "<article data-date='{{date}}'>"
        "<style>body { color: #111; }</style>"
        "<h1>{{ title }}</h1>"
        "<div>{{narrative_html}}</div>"
        "<script>const DATA = {{report_json}};</script>"
        "</article>",
        encoding="utf-8",
    )
    html_out = render_daily_report(
        date_label="2026-12-08",
        daily_digest={"title": "自定义模板", "summary": "含 </script> 注入测试"},
        sessions=[],
        template_path=tpl,
    )
    assert "data-date='2026-12-08'" in html_out
    assert "body { color: #111; }" in html_out
    assert "<h1>自定义模板</h1>" in html_out
    assert "</script> 注入测试" not in html_out
    assert "\\u003c/script\\u003e" in html_out


def test_render_daily_report_missing_template_falls_back_to_builtin(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "does-not-exist.html"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        html_out = render_daily_report(
            date_label="2026-12-08",
            daily_digest={"title": "回退测试", "summary": "OK"},
            sessions=[],
            template_path=missing,
        )
    assert "<!DOCTYPE html>" in html_out
    assert "回退测试" in html_out
    assert any("falling back" in str(item.message) for item in caught)


def test_write_daily_report_creates_file_atomically(tmp_path: Path) -> None:
    out_dir = tmp_path / "reports"
    path = write_daily_report(
        output_dir=out_dir,
        date_label="2026-12-08",
        daily_digest={"title": "原子写入测试", "summary": "OK"},
        sessions=[],
    )
    assert path == out_dir / "2026-12-08.html"
    assert path.exists()
    assert "原子写入测试" in path.read_text(encoding="utf-8")
    # No leftover temp files.
    assert [p.name for p in out_dir.iterdir()] == ["2026-12-08.html"]


# --------------------------------------------------------------- L2 triggers
def test_l2_generates_html_only_when_enabled_and_l2_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMEX_DATA_DIR", str(tmp_path))
    raw = RawStore(tmp_path / "raw.db")
    memory = MemoryStore(tmp_path / "memory.db")
    _seed_session(memory)

    router = _StubRouter(
        {
            "memory_operations": [
                {
                    "op": "add",
                    "category": "project",
                    "key": "memex-report",
                    "content": "L2 日报功能上线",
                    "confidence": 0.9,
                }
            ],
            "daily_digest": {
                "title": "Memex 日报落地",
                "summary": "完成了 L2 HTML 日报和自定义模板支持。",
                "narrative": "今天围绕 Memex 的 L2 日报展开，完成了核心渲染和配置接入。",
                "highlights": ["零额外 LLM 调用"],
                "open_questions": [],
            },
        }
    )

    out_dir = tmp_path / "my_reports"
    worker = ConsolidationWorker(
        raw_store=raw,
        memory_store=memory,
        router=router,  # type: ignore[arg-type]
        daily_report_config=DailyReportConfig(enabled=True, output_dir=out_dir),
    )

    # 1. dry_run must NOT trigger report generation.
    dry = worker.run(dry_run=True)
    assert dry.status == "ok"
    assert dry.report_path == ""
    assert not out_dir.exists()

    # 2. Real L2 run generates HTML report.
    real = worker.run(dry_run=False)
    assert real.status == "ok"
    assert real.sessions_processed == 1
    assert real.report_path
    report_file = Path(real.report_path)
    assert report_file.exists()
    content = report_file.read_text(encoding="utf-8")
    assert "Memex 日报落地" in content
    assert "今天围绕 Memex 的 L2 日报展开" in content

    # 3. Subsequent L2 run with NO new sessions must NOT trigger report generation.
    report_file.unlink()
    noop = worker.run(dry_run=False)
    assert noop.status == "ok"
    assert noop.sessions_processed == 0
    assert noop.report_path == ""
    assert not report_file.exists()

    memory.close()


def test_l2_does_not_generate_html_when_disabled_or_llm_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMEX_DATA_DIR", str(tmp_path))
    raw = RawStore(tmp_path / "raw.db")
    memory = MemoryStore(tmp_path / "memory.db")
    _seed_session(memory)

    # Disabled by default -> no report even on success.
    ok_router = _StubRouter(
        {"memory_operations": [], "daily_digest": {"title": "OK", "summary": "OK"}}
    )
    out_dir = tmp_path / "reports"
    worker_disabled = ConsolidationWorker(
        raw_store=raw,
        memory_store=memory,
        router=ok_router,  # type: ignore[arg-type]
        daily_report_config=DailyReportConfig(enabled=False, output_dir=out_dir),
    )
    res = worker_disabled.run(dry_run=False)
    assert res.status == "ok"
    assert res.report_path == ""
    assert not out_dir.exists()

    # Enabled, but L2 LLM fails -> no report and cursor does not advance.
    _seed_session(memory, ts=1765189900000)
    failing_router = _StubRouter(fail=True)
    worker_fail = ConsolidationWorker(
        raw_store=raw,
        memory_store=memory,
        router=failing_router,  # type: ignore[arg-type]
        daily_report_config=DailyReportConfig(enabled=True, output_dir=out_dir),
    )
    failed = worker_fail.run(dry_run=False)
    assert failed.status == "error"
    assert failed.report_path == ""
    assert not out_dir.exists()

    memory.close()


def _create_raw_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,
            source TEXT NOT NULL,
            event_type TEXT NOT NULL,
            app TEXT NOT NULL DEFAULT '',
            context_key TEXT NOT NULL DEFAULT '',
            text_content TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE activity_spans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            start_ts INTEGER NOT NULL,
            end_ts INTEGER NOT NULL,
            duration_sec REAL NOT NULL,
            app TEXT NOT NULL,
            app_name TEXT NOT NULL DEFAULT '',
            window_title TEXT NOT NULL DEFAULT '',
            context_key TEXT NOT NULL DEFAULT '',
            is_idle INTEGER NOT NULL DEFAULT 0,
            input_events INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE media_frames (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,
            app TEXT NOT NULL,
            window_title TEXT NOT NULL DEFAULT '',
            phash TEXT NOT NULL DEFAULT '',
            file_path TEXT NOT NULL DEFAULT '',
            ocr_text TEXT NOT NULL DEFAULT '',
            ocr_status TEXT NOT NULL DEFAULT 'pending',
            expired INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    return conn


def test_render_daily_report_reflections_and_xss_escaping() -> None:
    html_out = render_daily_report(
        date_label="2026-12-14",
        daily_digest={
            "title": "反思日报测试",
            "summary": "验证反思卡片渲染。",
            "reflections": [
                {
                    "category": "prompt_clarity",
                    "scene": "10:15 · Gemini",
                    "evidence": "帮我改一下这个接口 <script>alert(1)</script>",
                    "issue": "没有说明目标文件、期望返回格式和兼容性约束，导致多轮返工。",
                    "suggestion": "改写为：修改 report.py 的 render_daily_report，新增 reflections_html 字段并保持旧模板兼容。",
                },
                {
                    "category": "communication",
                    "scene": "18:25 · 飞书",
                    "evidence": "连大小写都分不清，就开始指点江山了",
                    "issue": "情绪化措辞容易激化矛盾，不利于推动方案落地。",
                    "suggestion": "先肯定安全诉求，再用 OWASP 规范客观解释登录页不宜暴露密码复杂度规则。",
                },
            ],
        },
        sessions=[],
    )
    assert "今日反思与建议" in html_out
    assert "Prompt 表达" in html_out
    assert "沟通语气" in html_out
    assert "直指问题" in html_out
    assert "建设性建议" in html_out
    assert "<script>alert(1)</script>" not in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out

    empty_out = render_daily_report(
        date_label="2026-12-14",
        daily_digest={"title": "空反思", "summary": "无"},
        sessions=[],
    )
    assert "今日暂无需要特别指出的表达或沟通反思" in empty_out


def test_digestion_config_raw_retention_days() -> None:
    assert load_digestion_config({}).raw_retention_days == 3
    assert load_digestion_config({"digestion": {"raw_retention_days": 7}}).raw_retention_days == 7
    assert load_digestion_config({"digestion": {"raw_retention_days": 0}}).raw_retention_days == 0


def test_raw_store_prune_digested_before_respects_cursor_and_cutoff(tmp_path: Path) -> None:
    db_path = tmp_path / "raw.db"
    conn = _create_raw_db(db_path)
    now = now_ms()
    old_ts = now - 4 * MS_PER_DAY
    recent_ts = now - 1 * MS_PER_DAY
    with conn:
        # id=1: old & digested -> MUST be deleted
        conn.execute(
            "INSERT INTO events (ts, source, event_type, text_content) VALUES (?, 'im', 'screen_ocr', 'old digested')",
            (old_ts,),
        )
        # id=2: recent & digested -> MUST be kept (within 3 days)
        conn.execute(
            "INSERT INTO events (ts, source, event_type, text_content) VALUES (?, 'im', 'screen_ocr', 'recent digested')",
            (recent_ts,),
        )
        # id=3: old & NOT yet digested (id > max_event_id=2) -> MUST be kept
        conn.execute(
            "INSERT INTO events (ts, source, event_type, text_content) VALUES (?, 'im', 'screen_ocr', 'old undigested')",
            (old_ts,),
        )
        conn.execute(
            "INSERT INTO activity_spans (start_ts, end_ts, duration_sec, app) VALUES (?, ?, 60, 'app')",
            (old_ts - 60000, old_ts),
        )
        conn.execute(
            "INSERT INTO activity_spans (start_ts, end_ts, duration_sec, app) VALUES (?, ?, 60, 'app')",
            (recent_ts - 60000, recent_ts),
        )
        conn.execute(
            "INSERT INTO media_frames (ts, app, ocr_status, expired) VALUES (?, 'im', 'done', 1)",
            (old_ts,),
        )
        conn.execute(
            "INSERT INTO media_frames (ts, app, ocr_status, expired) VALUES (?, 'im', 'pending', 0)",
            (old_ts,),
        )
    conn.close()

    raw = RawStore(db_path)
    pruned = raw.prune_digested_before(now - 3 * MS_PER_DAY, max_event_id=2)
    assert pruned == {"events": 1, "spans": 1, "media_frames": 1}

    verify = sqlite3.connect(str(db_path))
    remaining_ids = [row[0] for row in verify.execute("SELECT id FROM events ORDER BY id").fetchall()]
    assert remaining_ids == [2, 3]
    assert verify.execute("SELECT COUNT(*) FROM activity_spans").fetchone()[0] == 1
    assert verify.execute("SELECT ocr_status FROM media_frames").fetchall() == [("pending",)]
    verify.close()


def test_l2_passes_redacted_raw_evidence_and_prunes_after_3_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMEX_DATA_DIR", str(tmp_path))
    db_path = tmp_path / "raw.db"
    conn = _create_raw_db(db_path)
    now = now_ms()
    old_ts = now - 5 * MS_PER_DAY
    session_start = now - 60 * 60 * 1000
    session_end = now - 5 * 60 * 1000
    with conn:
        # id=1: 5 days old digested event -> pruned after real L2 run
        conn.execute(
            "INSERT INTO events (ts, source, event_type, context_key, text_content) "
            "VALUES (?, 'clipboard', 'clipboard_copy', 'iterm', 'old prompt from 5 days ago')",
            (old_ts,),
        )
        # id=2: today's event with a secret -> included in raw_evidence (redacted) & kept
        conn.execute(
            "INSERT INTO events (ts, source, event_type, context_key, text_content) "
            "VALUES (?, 'im', 'screen_ocr', 'feishu', '你这个需求太离谱了 sk-1234567890abcdefghij123456')",
            (session_start + 60_000,),
        )
    conn.close()

    raw = RawStore(db_path)
    memory = MemoryStore(tmp_path / "memory.db")
    memory.set_cursor(DEFAULT_CURSOR_NAME, 2)
    memory.insert_session(
        start_ts=session_start,
        end_ts=session_end,
        title="飞书需求讨论",
        summary="在飞书讨论登录页密码策略需求。",
        project="blade-oauth",
        people=[],
        decisions=[],
        open_questions=[],
        source_event_ids=[2],
    )

    router = _StubRouter(
        {
            "memory_operations": [],
            "daily_digest": {
                "title": "需求沟通复盘",
                "summary": "讨论了登录页密码策略。",
                "reflections": [
                    {
                        "category": "communication",
                        "scene": "飞书沟通",
                        "evidence": "你这个需求太离谱了",
                        "issue": "直接否定对方容易引发抵触。",
                        "suggestion": "改用安全标准解释风险并给出替代方案。",
                    }
                ],
            },
        }
    )

    out_dir = tmp_path / "reports"
    worker = ConsolidationWorker(
        raw_store=raw,
        memory_store=memory,
        router=router,  # type: ignore[arg-type]
        daily_report_config=DailyReportConfig(enabled=True, output_dir=out_dir),
        digestion_config=DigestionConfig(raw_retention_days=3),
    )

    # dry_run must NOT prune raw.db
    dry = worker.run(dry_run=True)
    assert dry.status == "ok"
    assert dry.raw_pruned == {}
    assert "raw_evidence" in router.last_user_prompt
    assert "你这个需求太离谱了" in router.last_user_prompt
    assert "sk-1234567890abcdefghij123456" not in router.last_user_prompt

    # real run writes report with reflections AND prunes 5-day-old digested event
    real = worker.run(dry_run=False)
    assert real.status == "ok"
    assert real.raw_pruned == {"events": 1, "spans": 0, "media_frames": 0}
    html_text = Path(real.report_path).read_text(encoding="utf-8")
    assert "直接否定对方容易引发抵触" in html_text
    assert "改用安全标准解释风险并给出替代方案" in html_text

    verify = sqlite3.connect(str(db_path))
    assert [r[0] for r in verify.execute("SELECT id FROM events").fetchall()] == [2]
    verify.close()
    memory.close()


def test_daily_report_auto_open_config_and_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMEX_DATA_DIR", str(tmp_path))
    assert load_daily_report_config({"daily_report": {"enabled": True}}).auto_open is False
    assert (
        load_daily_report_config(
            {"daily_report": {"enabled": True, "auto_open": True}}
        ).auto_open
        is True
    )

    raw = RawStore(tmp_path / "raw.db")
    memory = MemoryStore(tmp_path / "memory.db")
    _seed_session(memory)

    opened: list[Path] = []
    monkeypatch.setattr(
        ConsolidationWorker,
        "_open_report_in_browser",
        staticmethod(lambda path: opened.append(path) or True),
    )

    router = _StubRouter(
        {
            "memory_operations": [],
            "daily_digest": {"title": "自动打开测试", "summary": "测试 auto_open"},
        }
    )
    out_dir = tmp_path / "reports"
    worker = ConsolidationWorker(
        raw_store=raw,
        memory_store=memory,
        router=router,  # type: ignore[arg-type]
        daily_report_config=DailyReportConfig(
            enabled=True, output_dir=out_dir, auto_open=True
        ),
    )

    # dry_run must NOT open
    worker.run(dry_run=True)
    assert opened == []

    # real run writes report AND opens it
    res = worker.run(dry_run=False)
    assert res.status == "ok"
    assert len(opened) == 1
    assert str(opened[0]) == res.report_path
    memory.close()
