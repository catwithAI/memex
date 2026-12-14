"""Standalone HTML daily report renderer triggered after L2 consolidation.

Zero external dependencies: uses only Python's standard library so the
generated HTML is a single self-contained offline file.  The built-in template
uses a dark-mode Bento layout with interactive project/category filters and
itemised, one-topic-per-entry recaps so every distinct task stays easy to scan.

Users can optionally supply their own HTML template via
``daily_report.template_path`` using simple ``{{placeholder}}`` tokens (chosen
instead of ``str.format`` so CSS braces never need escaping).
"""

from __future__ import annotations

import html
import json
import os
import re
import tempfile
import warnings
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；!?])\s*|(?<=\.)\s+(?=[A-Z0-9\u4e00-\u9fff])")
_EXCLUDED_REPORT_APPS = frozenset(
    {
        "com.apple.loginwindow",
        "loginwindow",
        "com.apple.screensaver.engine",
        "screensaverengine",
    }
)

DEFAULT_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{{date}} · {{title}} — Memex Daily</title>
  <style>
    :root {
      --bg: #07090f;
      --card: rgba(255, 255, 255, 0.036);
      --card-hover: rgba(255, 255, 255, 0.055);
      --border: rgba(255, 255, 255, 0.09);
      --text: #f3f6fc;
      --muted: #93a0b8;
      --dim: #647189;
      --cyan: #38bdf8;
      --violet: #a78bfa;
      --emerald: #34d399;
      --amber: #fbbf24;
      --rose: #fb7185;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 32px 20px 72px;
      background:
        radial-gradient(620px circle at 12% 4%, rgba(56, 189, 248, 0.14), transparent 55%),
        radial-gradient(560px circle at 88% 8%, rgba(167, 139, 250, 0.14), transparent 55%),
        var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "PingFang SC", "Segoe UI", sans-serif;
      line-height: 1.65;
      -webkit-font-smoothing: antialiased;
    }
    .wrap { max-width: 1120px; margin: 0 auto; }
    .topbar {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 20px;
      font-size: 12px;
      color: var(--muted);
      flex-wrap: wrap;
      gap: 10px;
    }
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 5px 12px;
      border-radius: 999px;
      background: rgba(56, 189, 248, 0.12);
      border: 1px solid rgba(56, 189, 248, 0.28);
      color: #bae6fd;
      font-weight: 600;
      letter-spacing: 0.04em;
    }
    .dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--emerald);
      box-shadow: 0 0 10px var(--emerald);
    }
    .bento {
      display: grid;
      grid-template-columns: repeat(12, minmax(0, 1fr));
      gap: 16px;
    }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 20px;
      padding: 24px;
      backdrop-filter: blur(14px);
      -webkit-backdrop-filter: blur(14px);
      transition: border-color 0.2s ease, background 0.2s ease;
    }
    .card:hover {
      border-color: rgba(255, 255, 255, 0.16);
      background: var(--card-hover);
    }
    .span-12 { grid-column: span 12; }
    .span-8 { grid-column: span 8; }
    .span-7 { grid-column: span 7; }
    .span-6 { grid-column: span 6; }
    .span-5 { grid-column: span 5; }
    .span-4 { grid-column: span 4; }
    @media (max-width: 900px) {
      .span-8, .span-7, .span-6, .span-5, .span-4 { grid-column: span 12; }
    }
    .hero-card {
      background: linear-gradient(135deg, rgba(56, 189, 248, 0.1), rgba(167, 139, 250, 0.08) 55%, rgba(255, 255, 255, 0.02));
      padding: 28px 30px;
    }
    .hero-title {
      margin: 0 0 10px;
      font-size: clamp(24px, 3.2vw, 34px);
      line-height: 1.26;
      font-weight: 700;
      background: linear-gradient(95deg, #ffffff 0%, #c4b5fd 58%, #7dd3fc 100%);
      -webkit-background-clip: text;
      background-clip: text;
      color: transparent;
    }
    .hero-sub {
      margin: 0;
      color: var(--muted);
      font-size: 14.5px;
      max-width: 72ch;
    }
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 12px;
      height: 100%;
    }
    .kpi {
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid rgba(255, 255, 255, 0.06);
      border-radius: 14px;
      padding: 16px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
    }
    .kpi-label { font-size: 12px; color: var(--dim); }
    .kpi-val { font-size: 25px; font-weight: 700; letter-spacing: -0.02em; margin-top: 8px; }
    .kpi-val.c1 { color: var(--cyan); }
    .kpi-val.c2 { color: var(--violet); }
    .kpi-val.c3 { color: var(--emerald); }
    .card-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      margin-bottom: 16px;
      flex-wrap: wrap;
    }
    .card-title {
      margin: 0;
      font-size: 13px;
      font-weight: 700;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: var(--muted);
    }
    .story-list {
      list-style: none;
      margin: 0;
      padding: 0;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .story-item {
      display: flex;
      align-items: flex-start;
      gap: 12px;
      padding: 12px 14px;
      border-radius: 13px;
      background: rgba(255, 255, 255, 0.028);
      border: 1px solid rgba(255, 255, 255, 0.06);
    }
    .story-idx {
      flex-shrink: 0;
      font-size: 11px;
      font-weight: 700;
      font-variant-numeric: tabular-nums;
      color: var(--cyan);
      background: rgba(56, 189, 248, 0.12);
      border-radius: 7px;
      padding: 2px 7px;
      margin-top: 2px;
    }
    .story-text {
      margin: 0;
      font-size: 14.5px;
      color: #e2e8f5;
      line-height: 1.6;
    }
    .empty { color: var(--dim); font-size: 13.5px; margin: 0; }
    .stack-bar {
      display: flex;
      height: 12px;
      border-radius: 999px;
      overflow: hidden;
      background: rgba(255, 255, 255, 0.06);
      margin-bottom: 16px;
      gap: 2px;
    }
    .legend {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(145px, 1fr));
      gap: 10px;
    }
    .legend-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      font-size: 12.5px;
      padding: 8px 10px;
      border-radius: 10px;
      background: rgba(255, 255, 255, 0.025);
    }
    .legend-left { display: flex; align-items: center; gap: 8px; min-width: 0; }
    .swatch { width: 9px; height: 9px; border-radius: 3px; flex-shrink: 0; }
    .legend-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .legend-dur { color: var(--muted); font-variant-numeric: tabular-nums; flex-shrink: 0; }
    .chips { display: flex; gap: 6px; flex-wrap: wrap; }
    .chip {
      border: 1px solid var(--border);
      background: rgba(255, 255, 255, 0.03);
      color: var(--muted);
      border-radius: 999px;
      padding: 4px 11px;
      font-size: 12px;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .chip:hover, .chip.active {
      background: rgba(56, 189, 248, 0.16);
      border-color: rgba(56, 189, 248, 0.45);
      color: #e0f2fe;
    }
    .timeline { display: flex; flex-direction: column; gap: 12px; }
    .s-card {
      padding: 16px 18px;
      border-radius: 14px;
      background: rgba(255, 255, 255, 0.025);
      border: 1px solid rgba(255, 255, 255, 0.07);
    }
    .s-meta {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 12px;
      color: var(--dim);
      margin-bottom: 6px;
    }
    .s-time { color: var(--cyan); font-variant-numeric: tabular-nums; font-weight: 600; }
    .s-tag {
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 11px;
      background: rgba(167, 139, 250, 0.16);
      color: #ddd6fe;
    }
    .s-title { font-size: 15.5px; font-weight: 600; margin: 0 0 8px; color: var(--text); }
    .s-points {
      margin: 0;
      padding-left: 18px;
      display: flex;
      flex-direction: column;
      gap: 5px;
      font-size: 13.5px;
      color: var(--muted);
    }
    .s-dec {
      margin: 10px 0 0;
      padding: 8px 12px 8px 26px;
      border-radius: 10px;
      background: rgba(52, 211, 153, 0.06);
      border: 1px solid rgba(52, 211, 153, 0.14);
      font-size: 12.5px;
      color: #d1fae5;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .hl-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 10px; }
    .hl-list li {
      padding: 10px 12px;
      border-radius: 12px;
      background: rgba(52, 211, 153, 0.07);
      border: 1px solid rgba(52, 211, 153, 0.18);
      font-size: 13.5px;
      color: #d1fae5;
    }
    .hl-list.q li {
      background: rgba(251, 191, 36, 0.07);
      border-color: rgba(251, 191, 36, 0.2);
      color: #fef3c7;
    }
    .mem-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
      gap: 10px;
    }
    .m-card {
      padding: 13px 14px;
      border-radius: 13px;
      background: rgba(255, 255, 255, 0.025);
      border: 1px solid rgba(255, 255, 255, 0.07);
      font-size: 13px;
    }
    .m-top { display: flex; gap: 6px; align-items: center; margin-bottom: 6px; flex-wrap: wrap; }
    .m-cat {
      font-size: 11px;
      padding: 2px 8px;
      border-radius: 6px;
      background: rgba(255, 255, 255, 0.08);
      color: #e2e8f0;
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }
    .m-key { font-weight: 600; color: #f8fafc; }
    .m-body { color: var(--muted); font-size: 12.5px; }
    .ref-section {
      background: linear-gradient(135deg, rgba(251, 113, 133, 0.06), rgba(52, 211, 153, 0.04) 60%, rgba(255, 255, 255, 0.02));
      border-color: rgba(251, 113, 133, 0.22);
    }
    .ref-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
      gap: 12px;
    }
    .ref-card {
      padding: 15px 16px;
      border-radius: 14px;
      background: rgba(255, 255, 255, 0.028);
      border: 1px solid rgba(255, 255, 255, 0.08);
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .ref-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }
    .ref-cat {
      font-size: 11px;
      font-weight: 600;
      padding: 2px 9px;
      border-radius: 999px;
      letter-spacing: 0.03em;
    }
    .ref-cat.cat-prompt { background: rgba(167, 139, 250, 0.16); color: #ddd6fe; border: 1px solid rgba(167, 139, 250, 0.34); }
    .ref-cat.cat-comm { background: rgba(251, 113, 133, 0.16); color: #fecdd3; border: 1px solid rgba(251, 113, 133, 0.34); }
    .ref-cat.cat-work { background: rgba(251, 191, 36, 0.16); color: #fde68a; border: 1px solid rgba(251, 191, 36, 0.34); }
    .ref-cat.cat-other { background: rgba(56, 189, 248, 0.14); color: #bae6fd; border: 1px solid rgba(56, 189, 248, 0.3); }
    .ref-scene { font-size: 12px; color: var(--muted); }
    .ref-evidence {
      margin: 0;
      padding: 8px 11px;
      border-left: 2px solid rgba(147, 160, 184, 0.45);
      background: rgba(255, 255, 255, 0.025);
      border-radius: 0 8px 8px 0;
      font-size: 12.5px;
      color: #cbd5e1;
    }
    .ref-block { font-size: 13px; line-height: 1.55; }
    .ref-label {
      display: inline-block;
      font-size: 11px;
      font-weight: 700;
      margin-right: 6px;
      padding: 1px 6px;
      border-radius: 5px;
      vertical-align: 1px;
    }
    .ref-issue .ref-label { background: rgba(251, 113, 133, 0.18); color: #fda4af; }
    .ref-issue { color: #ffe4e6; }
    .ref-suggestion .ref-label { background: rgba(52, 211, 153, 0.18); color: #6ee7b7; }
    .ref-suggestion { color: #d1fae5; }
    footer {
      margin-top: 22px;
      text-align: center;
      font-size: 12px;
      color: var(--dim);
    }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <span class="pill"><span class="dot"></span>MEMEX DAILY · {{date}}</span>
      <span>Model: {{model_used}} · Generated {{generated_at}}</span>
    </div>

    <div class="bento">
      <section class="card hero-card span-8">
        <h1 class="hero-title">{{title}}</h1>
        <p class="hero-sub">{{summary}}</p>
      </section>

      <section class="card span-4">
        <div class="kpi-grid">
          <div class="kpi">
            <span class="kpi-label">活跃时长</span>
            <span class="kpi-val c1">{{stats_active_duration}}</span>
          </div>
          <div class="kpi">
            <span class="kpi-label">工作片段</span>
            <span class="kpi-val c2">{{stats_sessions}}</span>
          </div>
          <div class="kpi">
            <span class="kpi-label">记忆更新</span>
            <span class="kpi-val c3">{{stats_memories}}</span>
          </div>
        </div>
      </section>

      <section class="card span-7">
        <div class="card-head"><h2 class="card-title">今日事项 · What I Did</h2></div>
        {{narrative_html}}
      </section>

      <section class="card span-5">
        <div class="card-head"><h2 class="card-title">专注分布 · Focus Mix</h2></div>
        <div id="stackBar" class="stack-bar"></div>
        <div id="appLegend" class="legend"></div>
      </section>

      <section class="card span-6">
        <div class="card-head"><h2 class="card-title">今日亮点 · Highlights</h2></div>
        <ul id="hlList" class="hl-list"></ul>
      </section>

      <section class="card span-6">
        <div class="card-head"><h2 class="card-title">待解问题 · Open Questions</h2></div>
        <ul id="qList" class="hl-list q"></ul>
      </section>

      <section class="card span-12 ref-section">
        <div class="card-head"><h2 class="card-title">今日反思与建议 · Reflections</h2></div>
        {{reflections_html}}
      </section>

      <section class="card span-12">
        <div class="card-head">
          <h2 class="card-title">工作时间线 · Timeline</h2>
          <div id="projFilters" class="chips"></div>
        </div>
        <div id="timeline" class="timeline"></div>
      </section>

      <section class="card span-12">
        <div class="card-head">
          <h2 class="card-title">长期记忆图谱 · Memory Graph Updates</h2>
          <div id="catFilters" class="chips"></div>
        </div>
        <div id="memGrid" class="mem-grid"></div>
      </section>
    </div>

    <footer>Memex Local-First Memory Engine · Offline Single-File Brief</footer>
  </div>

  <script>
    const DATA = {{report_json}};
    const PALETTE = ["#38bdf8", "#a78bfa", "#34d399", "#fbbf24", "#fb7185", "#60a5fa", "#f472b6", "#2dd4bf"];
    const esc = (s) => String(s || "").replace(/[&<>"']/g, (c) => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
    const fmtTime = (ms) => {
      if (!ms) return "--:--";
      const d = new Date(Number(ms));
      return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
    };
    const fmtDur = (sec) => {
      const n = Math.max(0, Math.round(Number(sec) || 0));
      const h = Math.floor(n / 3600), m = Math.floor((n % 3600) / 60);
      return h ? `${h}h ${m}m` : (m ? `${m}m` : `${n}s`);
    };
    const splitPoints = (text) => {
      const clean = String(text || "").trim();
      if (!clean) return [];
      const lines = clean.split(/\\n+/).map((x) => x.replace(/^[-*•]\\s*/, "").trim()).filter(Boolean);
      if (lines.length > 1) return lines;
      const parts = clean.split(/(?<=[。！？；!?])\\s*/).map((x) => x.trim()).filter(Boolean);
      return parts.length > 1 ? parts : [clean];
    };

    // Focus mix
    const groups = ((DATA.behavior_stats || {}).groups || []).slice(0, 6);
    const bar = document.getElementById("stackBar");
    const leg = document.getElementById("appLegend");
    if (groups.length) {
      bar.innerHTML = groups.map((g, i) => {
        const pct = Math.max(2, (Number(g.share) || 0) * 100);
        return `<div title="${esc(g.name || g.key)} ${fmtDur(g.duration_sec)}" style="width:${pct}%;background:${PALETTE[i % PALETTE.length]}"></div>`;
      }).join("");
      leg.innerHTML = groups.map((g, i) => `<div class="legend-item">
        <span class="legend-left"><span class="swatch" style="background:${PALETTE[i % PALETTE.length]}"></span><span class="legend-name">${esc(g.name || g.key)}</span></span>
        <span class="legend-dur">${fmtDur(g.duration_sec)}</span>
      </div>`).join("");
    } else {
      leg.innerHTML = `<div class="empty">暂无应用统计数据</div>`;
    }

    // Highlights & Questions
    document.getElementById("hlList").innerHTML = (DATA.highlights || []).length
      ? DATA.highlights.map((x) => `<li>✦ ${esc(x)}</li>`).join("")
      : `<li>暂无亮点记录</li>`;
    document.getElementById("qList").innerHTML = (DATA.open_questions || []).length
      ? DATA.open_questions.map((x) => `<li>? ${esc(x)}</li>`).join("")
      : `<li>今日无待解问题</li>`;

    // Interactive Timeline (each summary broken into scannable bullets)
    const sessions = DATA.sessions || [];
    const projSet = Array.from(new Set(sessions.map((s) => s.project).filter(Boolean)));
    let activeProj = "ALL";
    const renderTimeline = () => {
      const list = activeProj === "ALL" ? sessions : sessions.filter((s) => s.project === activeProj);
      document.getElementById("timeline").innerHTML = list.map((s) => {
        const pts = splitPoints(s.summary);
        const dec = (s.decisions || []).slice(0, 5);
        return `<div class="s-card">
          <div class="s-meta">
            <span class="s-time">${fmtTime(s.start_ts)} → ${fmtTime(s.end_ts)}</span>
            ${s.project ? `<span class="s-tag">${esc(s.project)}</span>` : ""}
          </div>
          <div class="s-title">${esc(s.title)}</div>
          ${pts.length ? `<ul class="s-points">${pts.map((p) => `<li>${esc(p)}</li>`).join("")}</ul>` : ""}
          ${dec.length ? `<ul class="s-dec">${dec.map((d) => `<li>${esc(d)}</li>`).join("")}</ul>` : ""}
        </div>`;
      }).join("") || `<div class="empty">无匹配片段</div>`;
    };
    const pf = document.getElementById("projFilters");
    if (projSet.length > 1) {
      ["ALL", ...projSet].forEach((p) => {
        const btn = document.createElement("button");
        btn.className = "chip" + (p === "ALL" ? " active" : "");
        btn.textContent = p === "ALL" ? `全部 (${sessions.length})` : p;
        btn.onclick = () => {
          activeProj = p;
          pf.querySelectorAll(".chip").forEach((c) => c.classList.remove("active"));
          btn.classList.add("active");
          renderTimeline();
        };
        pf.appendChild(btn);
      });
    }
    renderTimeline();

    // Interactive Memory Categories
    const ops = DATA.memory_operations || [];
    const catSet = Array.from(new Set(ops.map((m) => m.category).filter(Boolean)));
    let activeCat = "ALL";
    const renderMems = () => {
      const list = activeCat === "ALL" ? ops : ops.filter((m) => m.category === activeCat);
      document.getElementById("memGrid").innerHTML = list.map((m) => `<div class="m-card">
        <div class="m-top">
          <span class="m-cat">${esc(m.category || "note")}</span>
          <span class="m-key">${esc(m.key)}</span>
        </div>
        <div class="m-body">${esc(m.content)}</div>
      </div>`).join("") || `<div class="empty">暂无记忆变更</div>`;
    };
    const cf = document.getElementById("catFilters");
    if (catSet.length > 1) {
      ["ALL", ...catSet].forEach((c) => {
        const btn = document.createElement("button");
        btn.className = "chip" + (c === "ALL" ? " active" : "");
        btn.textContent = c === "ALL" ? `全部 (${ops.length})` : c;
        btn.onclick = () => {
          activeCat = c;
          cf.querySelectorAll(".chip").forEach((x) => x.classList.remove("active"));
          btn.classList.add("active");
          renderMems();
        };
        cf.appendChild(btn);
      });
    }
    renderMems();
  </script>
</body>
</html>
"""


def _esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _fmt_time(ts_ms: Any) -> str:
    try:
        return datetime.fromtimestamp(int(ts_ms) / 1000).strftime("%H:%M")
    except (TypeError, ValueError, OSError):
        return "--:--"


def _fmt_duration(seconds: Any) -> str:
    try:
        total = max(0, int(seconds))
    except (TypeError, ValueError):
        return "-"
    if total == 0:
        return "0m"
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


def _string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, Sequence):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _split_narrative_items(narrative: Any, fallback_summary: str) -> list[str]:
    """Break narrative into one-topic-per-item short entries.

    Accepts either a list of strings (preferred L2 format) or prose text.
    Long single-paragraph prose is automatically split by sentence boundaries
    so multiple unrelated tasks never collapse into a wall of text.
    """
    if isinstance(narrative, Sequence) and not isinstance(narrative, (str, bytes)):
        items = [str(item).strip() for item in narrative if str(item).strip()]
        if items:
            return items

    source = (str(narrative).strip() if isinstance(narrative, str) else "") or (
        fallback_summary or ""
    ).strip()
    if not source:
        return []

    paragraphs = [
        re.sub(r"^[-*•]\s*", "", p.strip())
        for p in re.split(r"\n+", source)
        if p.strip()
    ]
    if len(paragraphs) > 1:
        return paragraphs

    # Single block: split into short per-topic sentences when long.
    if len(source) > 65:
        sentences = [
            s.strip() for s in _SENTENCE_SPLIT_RE.split(source) if s and s.strip()
        ]
        if len(sentences) > 1:
            return sentences
    return [source]


def _render_narrative(narrative: Any, fallback_summary: str) -> str:
    items = _split_narrative_items(narrative, fallback_summary)
    if not items:
        return '<p class="empty">暂无今日事项记录。</p>'
    rows = []
    for idx, item in enumerate(items, start=1):
        rows.append(
            f'<li class="story-item">'
            f'<span class="story-idx">{idx:02d}</span>'
            f'<p class="story-text">{_esc(item)}</p>'
            f"</li>"
        )
    return '<ol class="story-list">\n' + "\n".join(rows) + "\n</ol>"


def _render_bullets(items: Sequence[str], empty_text: str) -> str:
    cleaned = [item.strip() for item in items if item and item.strip()]
    if not cleaned:
        return f'<p class="empty">{_esc(empty_text)}</p>'
    lis = "\n".join(f"<li>{_esc(item)}</li>" for item in cleaned)
    return f'<ul class="bullets">\n{lis}\n</ul>'


_REFLECTION_CAT_META: dict[str, tuple[str, str]] = {
    "prompt_clarity": ("Prompt 表达", "cat-prompt"),
    "communication": ("沟通语气", "cat-comm"),
    "workflow": ("工作习惯", "cat-work"),
}


def _normalize_reflections(value: Any) -> list[dict[str, str]]:
    """Coerce L2 ``daily_digest.reflections`` into clean structured dicts."""
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    out: list[dict[str, str]] = []
    for item in value:
        if isinstance(item, Mapping):
            category = str(item.get("category") or "").strip().lower()
            scene = str(item.get("scene") or "").strip()
            evidence = str(item.get("evidence") or "").strip()
            issue = str(item.get("issue") or "").strip()
            suggestion = str(item.get("suggestion") or "").strip()
            if not (issue or suggestion):
                continue
            out.append(
                {
                    "category": category or "other",
                    "scene": scene,
                    "evidence": evidence,
                    "issue": issue,
                    "suggestion": suggestion,
                }
            )
        elif isinstance(item, str) and item.strip():
            out.append(
                {
                    "category": "other",
                    "scene": "",
                    "evidence": "",
                    "issue": item.strip(),
                    "suggestion": "",
                }
            )
    return out


def _render_reflections(reflections: Sequence[Mapping[str, Any]]) -> str:
    items = _normalize_reflections(reflections)
    if not items:
        return '<p class="empty">今日暂无需要特别指出的表达或沟通反思。</p>'
    cards: list[str] = ['<div class="ref-grid">']
    for item in items:
        label, cls = _REFLECTION_CAT_META.get(
            item["category"], ("复盘建议", "cat-other")
        )
        scene_html = (
            f'<span class="ref-scene">{_esc(item["scene"])}</span>'
            if item["scene"]
            else ""
        )
        evidence_html = (
            f'<blockquote class="ref-evidence">{_esc(item["evidence"])}</blockquote>'
            if item["evidence"]
            else ""
        )
        issue_html = (
            f'<div class="ref-block ref-issue">'
            f'<span class="ref-label">直指问题</span>{_esc(item["issue"])}'
            f"</div>"
            if item["issue"]
            else ""
        )
        suggestion_html = (
            f'<div class="ref-block ref-suggestion">'
            f'<span class="ref-label">建设性建议</span>{_esc(item["suggestion"])}'
            f"</div>"
            if item["suggestion"]
            else ""
        )
        cards.append(
            f'<article class="ref-card">'
            f'<div class="ref-top"><span class="ref-cat {cls}">{_esc(label)}</span>{scene_html}</div>'
            f"{evidence_html}{issue_html}{suggestion_html}"
            f"</article>"
        )
    cards.append("</div>")
    return "\n".join(cards)


def _render_sessions(sessions: Sequence[Mapping[str, Any]]) -> str:
    if not sessions:
        return '<p class="empty">暂无工作片段。</p>'
    parts: list[str] = ['<div class="session-list">']
    for session in sessions:
        start_label = _fmt_time(session.get("start_ts"))
        end_label = _fmt_time(session.get("end_ts"))
        project = str(session.get("project") or "").strip()
        title = str(session.get("title") or "").strip() or "Untitled session"
        summary = str(session.get("summary") or "").strip()
        decisions = _string_list(session.get("decisions"))

        meta = f"<span>{start_label} – {end_label}</span>"
        if project:
            meta += f' <span class="tag tag-accent">{_esc(project)}</span>'

        decisions_html = ""
        if decisions:
            d_items = "".join(f"<li>{_esc(d)}</li>" for d in decisions[:6])
            decisions_html = f'<ul class="session-decisions">{d_items}</ul>'

        summary_points = _split_narrative_items(summary, "")
        if len(summary_points) > 1:
            s_items = "".join(f"<li>{_esc(p)}</li>" for p in summary_points)
            summary_html = f'<ul class="s-points">{s_items}</ul>'
        elif summary_points:
            summary_html = f'<p class="session-summary">{_esc(summary_points[0])}</p>'
        else:
            summary_html = ""
        parts.append(
            f'<div class="session">'
            f'<div class="session-meta">{meta}</div>'
            f'<div class="session-title">{_esc(title)}</div>'
            f"{summary_html}{decisions_html}"
            f"</div>"
        )
    parts.append("</div>")
    return "\n".join(parts)


def _render_memories(operations: Sequence[Mapping[str, Any]]) -> str:
    if not operations:
        return '<p class="empty">本次无新增或更新的长期记忆。</p>'
    parts: list[str] = ['<div class="memory-list">']
    for op_item in operations:
        op = str(op_item.get("op") or "add").strip().lower()
        op_cls = {
            "add": "op-add",
            "update": "op-update",
            "deprecate": "op-deprecate",
        }.get(op, "op-update")
        op_label = {"add": "+ ADD", "update": "~ UPD", "deprecate": "- DEP"}.get(
            op, op.upper()
        )
        category = str(op_item.get("category") or "").strip()
        key = str(op_item.get("key") or "").strip()
        content = str(op_item.get("content") or "").strip()
        cat_html = f'<span class="tag">{_esc(category)}</span>' if category else ""
        parts.append(
            f'<div class="memory-item">'
            f'<span class="{op_cls}">{_esc(op_label)}</span>'
            f"{cat_html}"
            f'<span class="memory-key">{_esc(key)}</span>'
            f'<span class="memory-content">{_esc(content)}</span>'
            f"</div>"
        )
    parts.append("</div>")
    return "\n".join(parts)


def _filter_behavior_stats(
    behavior_stats: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Strip lock-screen / screen-saver apps from behavior stats and rebalance shares."""
    if not isinstance(behavior_stats, Mapping):
        return {}
    filtered = dict(behavior_stats)
    raw_groups = behavior_stats.get("groups")
    if not isinstance(raw_groups, Sequence):
        return filtered

    kept: list[dict[str, Any]] = []
    for item in raw_groups:
        if not isinstance(item, Mapping):
            continue
        key = str(item.get("key") or "").strip().lower()
        name = str(item.get("name") or "").strip().lower()
        if key in _EXCLUDED_REPORT_APPS or name in _EXCLUDED_REPORT_APPS:
            continue
        kept.append(dict(item))

    total_sec = sum(max(0.0, float(item.get("duration_sec") or 0.0)) for item in kept)
    for item in kept:
        dur = max(0.0, float(item.get("duration_sec") or 0.0))
        item["share"] = round(dur / total_sec, 4) if total_sec > 0 else 0.0

    filtered["groups"] = kept
    return filtered


def _render_apps(behavior_stats: Mapping[str, Any] | None) -> str:
    cleaned = _filter_behavior_stats(behavior_stats)
    groups = cleaned.get("groups")
    if not isinstance(groups, Sequence) or not groups:
        return '<p class="empty">暂无应用统计数据。</p>'
    rows: list[str] = []
    for item in list(groups)[:8]:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or item.get("key") or "Unknown").strip()
        dur = item.get("duration_sec") or 0
        try:
            share = max(0.0, min(1.0, float(item.get("share") or 0.0)))
        except (TypeError, ValueError):
            share = 0.0
        pct = max(2, int(round(share * 100))) if dur else 0
        rows.append(
            f'<div class="app-row">'
            f'<div class="app-name" title="{_esc(name)}">{_esc(name)}</div>'
            f'<div class="bar-track"><div class="bar-fill" style="width:{pct}%"></div></div>'
            f'<div class="app-dur">{_esc(_fmt_duration(dur))}</div>'
            f"</div>"
        )
    return "\n".join(rows) if rows else '<p class="empty">暂无应用统计数据。</p>'


def _safe_json_for_script(payload: Any) -> str:
    """Serialize JSON safely so ``</script>`` cannot break an HTML template."""
    return (
        json.dumps(payload, ensure_ascii=False, indent=2)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _load_template(template_path: Path | None) -> str:
    if template_path is None:
        return DEFAULT_TEMPLATE
    path = Path(template_path).expanduser()
    try:
        content = path.read_text(encoding="utf-8")
        if content.strip():
            return content
        warnings.warn(
            f"daily report template {path} is empty; falling back to built-in template"
        )
    except OSError as exc:
        warnings.warn(
            f"failed to read daily report template {path} ({exc}); falling back to built-in template"
        )
    return DEFAULT_TEMPLATE


def render_daily_report(
    *,
    date_label: str,
    daily_digest: Mapping[str, Any],
    sessions: Sequence[Mapping[str, Any]],
    memory_operations: Sequence[Mapping[str, Any]] = (),
    behavior_stats: Mapping[str, Any] | None = None,
    model_used: str = "",
    generated_at: datetime | None = None,
    template_path: Path | None = None,
) -> str:
    """Render a standalone HTML daily report from L2 outputs."""
    title = str(daily_digest.get("title") or "").strip() or f"{date_label} Daily Brief"
    summary = str(daily_digest.get("summary") or "").strip()
    raw_narrative = daily_digest.get("narrative")
    narrative_items = _split_narrative_items(raw_narrative, summary)
    highlights = _string_list(daily_digest.get("highlights"))
    open_questions = _string_list(daily_digest.get("open_questions"))
    reflections = _normalize_reflections(daily_digest.get("reflections"))

    # Keep the hero lead concise (one short sentence) when summary is long.
    hero_summary = summary
    if len(hero_summary) > 90:
        first_sentences = _split_narrative_items(hero_summary, "")
        if first_sentences:
            hero_summary = first_sentences[0]

    cleaned_stats = _filter_behavior_stats(behavior_stats)
    active_sec = cleaned_stats.get("active_duration_sec") if cleaned_stats else None
    active_label = _fmt_duration(active_sec) if active_sec is not None else "-"
    now_dt = generated_at or datetime.now()

    report_payload = {
        "date": date_label,
        "title": title,
        "summary": summary,
        "narrative": narrative_items,
        "highlights": highlights,
        "open_questions": open_questions,
        "reflections": reflections,
        "sessions": list(sessions),
        "memory_operations": list(memory_operations),
        "behavior_stats": cleaned_stats,
        "model_used": model_used,
        "generated_at": now_dt.isoformat(timespec="seconds"),
    }

    context: dict[str, str] = {
        "date": _esc(date_label),
        "title": _esc(title),
        "summary": _esc(hero_summary),
        "narrative_html": _render_narrative(raw_narrative, summary),
        "highlights_html": _render_bullets(highlights, "今日暂无特别标注的亮点。"),
        "open_questions_html": _render_bullets(open_questions, "今日暂无未决问题。"),
        "reflections_html": _render_reflections(reflections),
        "sessions_html": _render_sessions(sessions),
        "memories_html": _render_memories(memory_operations),
        "apps_html": _render_apps(cleaned_stats),
        "stats_sessions": str(len(sessions)),
        "stats_active_duration": _esc(active_label),
        "stats_memories": str(len(memory_operations)),
        "model_used": _esc(model_used or "unknown"),
        "generated_at": _esc(now_dt.strftime("%Y-%m-%d %H:%M:%S")),
        "report_json": _safe_json_for_script(report_payload),
    }

    template = _load_template(template_path)

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        return context.get(key, match.group(0))

    return _PLACEHOLDER_RE.sub(_replace, template)


def write_daily_report(
    *,
    output_dir: Path,
    date_label: str,
    daily_digest: Mapping[str, Any],
    sessions: Sequence[Mapping[str, Any]],
    memory_operations: Sequence[Mapping[str, Any]] = (),
    behavior_stats: Mapping[str, Any] | None = None,
    model_used: str = "",
    generated_at: datetime | None = None,
    template_path: Path | None = None,
) -> Path:
    """Render and atomically write ``<output_dir>/<date_label>.html``."""
    target_dir = Path(output_dir).expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_date = re.sub(r"[^0-9A-Za-z_-]", "_", date_label) or "daily"
    target_path = target_dir / f"{safe_date}.html"

    rendered = render_daily_report(
        date_label=date_label,
        daily_digest=daily_digest,
        sessions=sessions,
        memory_operations=memory_operations,
        behavior_stats=behavior_stats,
        model_used=model_used,
        generated_at=generated_at,
        template_path=template_path,
    )

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{safe_date}.", suffix=".tmp", dir=str(target_dir)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(rendered)
        os.replace(tmp_name, target_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target_path
