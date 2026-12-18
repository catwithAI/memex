"""Five-layer compaction & noise reduction for raw activity chunks.

The pipeline turns a noisy stream of raw events (``app_focus`` heartbeats,
browser visits, terminal keystrokes, clipboard copies, OCR'd chat screens) into
a single, token-bounded prompt chunk:

1. **Privacy gateway** – :class:`~memex.privacy.PrivacyFilter` excludes
   sensitive apps/domains/keywords and redacts secrets.
2. **System / app focus** – individual ``app_focus`` events are folded into a
   duration-weighted focus summary built from ``activity_spans``.
3. **Browser** – noisy URLs are dropped, URLs normalized, visits merged and page
   text cleaned of boilerplate.
4. **Terminal / clipboard** – navigation noise is filtered, repeated commands
   collapsed, and redundant clipboard items folded away.
5. **IM** – OCR chrome, timestamps and badges are stripped, frames deduplicated
   and grouped per conversation.

The final prompt is packed against a dynamic token budget, trimming the least
valuable sections first so the chunk always fits.
"""

from __future__ import annotations

import math
import re
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .privacy import PrivacyFilter

__all__ = [
    "CompactionConfig",
    "CompactionStats",
    "CompactedChunk",
    "Compactor",
    "estimate_tokens",
]


# ------------------------------------------------------------------- config
@dataclass(frozen=True, slots=True)
class CompactionConfig:
    """Token/char budgets and noise thresholds for one compacted chunk."""

    max_token_budget: int = 3500
    max_page_content_chars: int = 550
    max_test_host_page_chars: int = 150
    max_im_group_chars: int = 1800
    max_clipboard_chars: int = 240
    min_span_duration_sec: float = 3.0
    min_clipboard_chars: int = 4
    # Mixed CJK/EN heuristic; 3500 tokens ~= 10500 chars.
    chars_per_token: float = 3.0
    test_hosts: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "CompactionConfig":
        if not data:
            return cls()
        defaults = cls()
        values: dict[str, Any] = {}
        for key in (
            "max_token_budget",
            "max_page_content_chars",
            "max_test_host_page_chars",
            "max_im_group_chars",
            "max_clipboard_chars",
            "min_clipboard_chars",
        ):
            values[key] = _coerce_int(data.get(key), getattr(defaults, key))
        for key in ("min_span_duration_sec", "chars_per_token"):
            values[key] = _coerce_float(data.get(key), getattr(defaults, key))
        raw_hosts = data.get("test_hosts")
        if isinstance(raw_hosts, str):
            raw_hosts = [raw_hosts]
        if isinstance(raw_hosts, Sequence):
            values["test_hosts"] = tuple(
                str(h).strip().lower() for h in raw_hosts if str(h).strip()
            )
        return cls(**values)

    @property
    def max_chars(self) -> int:
        return max(0, int(self.max_token_budget * self.chars_per_token))


def _coerce_int(value: Any, default: int) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _coerce_float(value: Any, default: float) -> float:
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


# -------------------------------------------------------------------- stats
@dataclass(slots=True)
class CompactionStats:
    """Counters describing how much noise the pipeline removed."""

    raw_events: int = 0
    excluded_events: int = 0
    folded_app_focus: int = 0
    folded_noise_events: int = 0
    redactions: int = 0
    kept_items: int = 0
    raw_chars: int = 0
    compacted_chars: int = 0
    estimated_tokens: int = 0
    compression_ratio: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_events": self.raw_events,
            "excluded_events": self.excluded_events,
            "folded_app_focus": self.folded_app_focus,
            "folded_noise_events": self.folded_noise_events,
            "redactions": self.redactions,
            "kept_items": self.kept_items,
            "raw_chars": self.raw_chars,
            "compacted_chars": self.compacted_chars,
            "estimated_tokens": self.estimated_tokens,
            "compression_ratio": self.compression_ratio,
        }


@dataclass(slots=True)
class CompactedChunk:
    """A token-bounded, privacy-safe digest of one activity chunk."""

    start_ts: int = 0
    end_ts: int = 0
    project: str = ""
    focus_summary: str = ""
    prompt_text: str = ""
    stats: CompactionStats = field(default_factory=CompactionStats)
    source_event_ids: list[int] = field(default_factory=list)
    has_signal: bool = False


# -------------------------------------------------------------- token count
_CJK_RE = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]"
)


def estimate_tokens(text: str) -> int:
    """CJK-aware token estimate (CJK ~1.5 chars/token, ASCII ~4 chars/token)."""
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = max(0, len(text) - cjk)
    return int(math.ceil(cjk / 1.5 + other / 4.0))


# ----------------------------------------------------------------- constants
_NAV_COMMANDS = {
    "ls",
    "ll",
    "la",
    "cd",
    "pwd",
    "clear",
    "cls",
    "history",
    "exit",
    "echo",
}

_COMMAND_BREAKERS = ("|", "&&", "||", ";", ">", "<", "`", "$(")

# Commands whose repeated occurrences carry real semantic signal.
_PRESERVED_BASE_COMMANDS = {
    "git",
    "docker",
    "docker-compose",
    "kubectl",
    "helm",
    "terraform",
    "ansible",
    "deploy",
    "make",
    "cargo",
    "npm",
    "pnpm",
    "yarn",
    "uv",
    "poetry",
    "go",
    "gradle",
    "mvn",
    "ssh",
    "scp",
    "rsync",
    "systemctl",
    "brew",
}

_NOISY_SCHEMES = {
    "chrome",
    "chrome-extension",
    "chrome-search",
    "about",
    "edge",
    "moz-extension",
    "devtools",
    "view-source",
    "file",
}

_OAUTH_MARKERS = (
    "/oauth/authorize",
    "/oauth2/authorize",
    "/login/oauth",
    "/oauth/callback",
    "/auth/callback",
    "/signin/oauth",
    "/openid-connect",
    "/sso/oauth",
)

_TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "dclid",
    "msclkid",
    "spm",
    "ref",
    "ref_src",
    "mc_cid",
    "mc_eid",
    "igshid",
    "yclid",
    "_ga",
    "_gl",
}

_BOILERPLATE_RE = re.compile(
    r"^(?:cookies?(?:\s+policy)?|privacy(?:\s+policy)?|terms(?:\s+of\s+(?:use|service))?"
    r"|copyright|©.*|all rights reserved|sign\s+in|sign\s+up|log\s+in|subscribe"
    r"|accept\s+all|reject\s+all|manage\s+(?:preferences|cookies)|advertisement)\b",
    re.IGNORECASE,
)
_CN_BOILERPLATE_RE = re.compile(r"^(?:隐私政策|隐私声明|服务条款|登录|注册|订阅|版权所有)")
_NAV_CHROME_WORDS = {
    "home",
    "menu",
    "search",
    "share",
    "more",
    "next",
    "previous",
    "prev",
    "back",
    "top",
    "skip to content",
    "navigation",
    "main menu",
    "toggle navigation",
    "open menu",
    "close",
    "close menu",
}

_IM_TIME_RE = re.compile(
    r"^(?:(?:昨天|今天|前天|星期[一二三四五六日天]|周[一二三四五六日天])\s*)?"
    r"\d{1,2}:\d{2}(?::\d{2})?$"
)
_IM_DAY_RE = re.compile(r"^(?:星期|周)[一二三四五六日天]$")
_IM_BADGE_RE = re.compile(r"^\d{1,3}\+?$")
_MEANINGFUL_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]")
_IM_CHROME_WORDS = {
    "消息",
    "云文档",
    "日历",
    "工作台",
    "通讯录",
    "搜索",
    "置顶",
    "免打扰",
    "群聊",
    "全部",
    "未读",
    "飞书",
    "钉钉",
    "slack",
    "threads",
    "channels",
    "direct messages",
    "huddles",
    "inbox",
    "mentions",
    "activity",
    "search",
    "home",
    "later",
    "drafts",
    "sent",
    "files",
    "settings",
    "notifications",
    "people",
    "apps",
    "help",
    "new message",
    "messages",
    "channel browser",
    "jump to",
    "threads",
}


# -------------------------------------------------------------- module utils
def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().casefold() in {"1", "true", "yes", "y"}
    return bool(value)


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _event_source(event: Mapping[str, Any]) -> str:
    return str(event.get("source") or "").strip().lower()


def _event_type(event: Mapping[str, Any]) -> str:
    return str(event.get("event_type") or "").strip().lower()


def _payload(event: Mapping[str, Any]) -> Mapping[str, Any]:
    payload = event.get("payload")
    return payload if isinstance(payload, Mapping) else {}


def _is_app_focus(event: Mapping[str, Any]) -> bool:
    return _event_type(event) == "app_focus"


def _event_chars(event: Mapping[str, Any]) -> int:
    total = len(str(event.get("text_content") or ""))
    total += _value_chars(event.get("payload"))
    return total


def _value_chars(value: Any) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, Mapping):
        return sum(_value_chars(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return sum(_value_chars(item) for item in value)
    return 0


def _fmt_duration(duration_sec: float) -> str:
    seconds = max(0.0, float(duration_sec))
    if seconds >= 3600:
        hours = int(seconds // 3600)
        minutes = int(round((seconds % 3600) / 60))
        if minutes >= 60:
            hours += 1
            minutes = 0
        return f"{hours}h{minutes}m" if minutes else f"{hours}h"
    minutes = int(round(seconds / 60))
    if minutes >= 1:
        return f"{minutes}m"
    return f"{int(round(seconds))}s"


def _span_duration(span: Mapping[str, Any]) -> float:
    value = span.get("duration_sec")
    if value is not None:
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            pass
    try:
        start = float(span.get("start_ts") or 0)
        end = float(span.get("end_ts") or 0)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, (end - start) / 1000.0)


def _norm_text(text: str) -> str:
    return " ".join(text.split()).casefold()


# -------------------------------------------------------------------- browser
def _is_noisy_url(url: str) -> bool:
    raw = (url or "").strip()
    if not raw:
        return True
    lowered = raw.casefold()
    if lowered.startswith(
        (
            "chrome://",
            "chrome-extension://",
            "chrome-search://",
            "about:",
            "edge://",
            "moz-extension://",
            "devtools://",
            "view-source:",
            "file://",
        )
    ):
        return True
    try:
        parts = urlsplit(raw)
    except ValueError:
        return True
    scheme = parts.scheme.casefold()
    if scheme and scheme not in ("http", "https"):
        if scheme in _NOISY_SCHEMES:
            return True
    host = (parts.hostname or "").casefold()
    path = (parts.path or "").casefold()
    if not host or host in {"newtab", "blank"}:
        return True
    if path in {"/newtab", "/blank"}:
        return True
    if any(marker in path for marker in _OAUTH_MARKERS):
        return True
    return False


def _is_tracking_param(name: str) -> bool:
    key = name.casefold()
    return key.startswith("utm_") or key in _TRACKING_PARAMS


def _normalize_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""
    scheme = (parts.scheme or "https").casefold()
    netloc = parts.netloc.casefold()
    path = parts.path or "/"
    path = path.rstrip("/") or "/"
    pairs = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(key)
    ]
    query = urlencode(pairs, doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def _domain_from_url(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").strip().lower()
    except ValueError:
        return ""


def _clean_page_content(text: str, max_chars: int) -> str:
    if not text or max_chars <= 0:
        return ""
    lines: list[str] = []
    for raw_line in text.splitlines():
        line = " ".join(raw_line.split())
        if not line:
            continue
        if _BOILERPLATE_RE.match(line) or _CN_BOILERPLATE_RE.match(line):
            continue
        if len(line) <= 12 and line.casefold() in _NAV_CHROME_WORDS:
            continue
        if not _MEANINGFUL_RE.search(line):
            continue
        lines.append(line)

    counts = Counter(line.casefold() for line in lines)
    kept: list[str] = []
    seen: set[str] = set()
    for line in lines:
        key = line.casefold()
        if key in seen:
            continue
        seen.add(key)
        if len(line) <= 12 and counts[key] > 1:
            continue
        kept.append(line)
    if not kept:
        return ""

    def score(line: str) -> float:
        value = min(len(line), 400) / 10.0
        if line[-1:] in ".!?。！？":
            value += 2.0
        if re.search(r"\d", line):
            value += 1.0
        if "?" in line or "？" in line:
            value += 1.0
        if len(line) <= 12:
            value -= 1.0
        return value

    ranked = sorted(enumerate(kept), key=lambda item: (-score(item[1]), item[0]))
    selected: list[tuple[int, str]] = []
    used = 0
    for index, line in ranked:
        cost = len(line) + (1 if selected else 0)
        if used + cost > max_chars:
            continue
        selected.append((index, line))
        used += cost
    if not selected:
        selected = [(0, kept[0][:max_chars].rstrip())]
    selected.sort(key=lambda item: item[0])
    result = "\n".join(line for _, line in selected)
    return result[:max_chars].rstrip()


# ------------------------------------------------------------------- terminal
def _is_nav_command(command: str) -> bool:
    text = " ".join(command.split())
    if not text:
        return True
    if any(token in text for token in _COMMAND_BREAKERS):
        return False
    tokens = text.split()
    if not tokens:
        return True
    head = tokens[0].casefold()
    if head in {"sudo", "command", "exec"} and len(tokens) > 1:
        head = tokens[1].casefold()
    return head in _NAV_COMMANDS


def _base_command(command: str) -> str:
    tokens = command.split()
    if not tokens:
        return ""
    index = 0
    while index < len(tokens) and "=" in tokens[index] and not tokens[index].startswith("-"):
        index += 1
    if index >= len(tokens):
        return tokens[0].casefold()
    head = tokens[index].casefold()
    if head in {"sudo", "command", "exec"} and index + 1 < len(tokens):
        head = tokens[index + 1].casefold()
    return head


def _preserves_duplicates(command: str) -> bool:
    return _base_command(command) in _PRESERVED_BASE_COMMANDS


# ------------------------------------------------------------------------ IM
def _clean_im_line(line: str) -> str:
    text = " ".join(line.split())
    if not text:
        return ""
    folded = text.casefold()
    if folded in _IM_CHROME_WORDS:
        return ""
    if _IM_TIME_RE.match(text) or _IM_DAY_RE.match(text):
        return ""
    if _IM_BADGE_RE.match(text):
        return ""
    if len(text) <= 2:
        return ""
    if not _MEANINGFUL_RE.search(text):
        return ""
    return text


def _extract_im_lines(text: str) -> list[str]:
    lines: list[str] = []
    for raw_line in text.splitlines():
        cleaned = _clean_im_line(raw_line)
        if cleaned:
            lines.append(cleaned)
    return lines


def _is_duplicate_line(candidate: str, existing: Sequence[str]) -> bool:
    norm = _norm_text(candidate)
    if not norm:
        return True
    for old in existing:
        old_norm = _norm_text(old)
        if not old_norm:
            continue
        if norm == old_norm:
            return True
        if len(norm) >= 4 and (norm in old_norm or old_norm in norm):
            return True
        if (
            len(norm) >= 8
            and len(old_norm) >= 8
            and SequenceMatcher(None, norm, old_norm).ratio() >= 0.9
        ):
            return True
    return False


# ------------------------------------------------------------------ compactor
class Compactor:
    """Apply privacy filtering and five-layer compaction to a raw chunk."""

    def __init__(
        self,
        privacy_filter: PrivacyFilter | None = None,
        config: CompactionConfig | None = None,
    ) -> None:
        self.privacy = privacy_filter or PrivacyFilter()
        self.config = config or CompactionConfig()

    # ---------------------------------------------------------------- public
    def compact_chunk(
        self,
        events: Sequence[Mapping[str, Any]],
        spans: Sequence[Mapping[str, Any]] = (),
        project: str = "",
    ) -> CompactedChunk:
        ordered = sorted(
            (dict(event) for event in events),
            key=lambda event: (
                _int_or_none(event.get("ts")) or 0,
                _int_or_none(event.get("id")) or 0,
            ),
        )
        span_list = [dict(span) for span in spans]
        source_ids = [
            int(event["id"])
            for event in ordered
            if _int_or_none(event.get("id")) is not None
        ]
        raw_chars = sum(_event_chars(event) for event in ordered)

        sanitized: list[dict[str, Any]] = []
        excluded_events = 0
        redactions = 0
        for event in ordered:
            clean, stats = self.privacy.sanitize_event(event)
            redactions += int(stats.get("redactions", 0))
            if clean is None:
                excluded_events += 1
                continue
            sanitized.append(clean)

        # ---- layer 2: focus summary / app_focus folding
        (
            focus_summary,
            active_focus_sec,
            folded_app_focus,
            app_focus_counter,
        ) = self._build_focus(sanitized, span_list)

        # ---- layer 3: browser
        browser_items, browser_haystacks, browser_noise = self._build_browser(
            sanitized
        )

        # ---- layer 4a: terminal
        terminal_items, terminal_haystacks, terminal_noise = self._build_terminal(
            sanitized
        )

        # ---- layer 5: IM
        im_groups = self._build_im(sanitized)

        # ---- layer 4b: clipboard (needs terminal + browser haystacks)
        (
            clipboard_items,
            clipboard_noise,
            other_items,
        ) = self._build_clipboard_and_other(
            sanitized, [*terminal_haystacks, *browser_haystacks]
        )

        folded_noise = browser_noise + terminal_noise + clipboard_noise

        state = {
            "focus": focus_summary,
            "im": im_groups,
            "terminal": [self._render_terminal(item) for item in terminal_items],
            "browser": browser_items,
            "clipboard": clipboard_items,
        }
        prompt_text = self._pack(state)

        kept_items = (
            sum(len(group["lines"]) for group in state["im"])
            + len(state["terminal"])
            + len(state["browser"])
            + len(state["clipboard"])
            + other_items
        )
        compacted_chars = len(prompt_text)
        estimated_tokens = estimate_tokens(prompt_text)
        compression_ratio = 0.0
        if raw_chars > 0:
            compression_ratio = max(
                0.0, min(1.0, 1.0 - compacted_chars / raw_chars)
            )

        start_ts, end_ts = self._chunk_bounds(ordered, span_list)
        resolved_project = project.strip() or self._infer_project(
            sanitized, span_list
        )

        return CompactedChunk(
            start_ts=start_ts,
            end_ts=end_ts,
            project=resolved_project,
            focus_summary=str(state["focus"]),
            prompt_text=prompt_text,
            stats=CompactionStats(
                raw_events=len(ordered),
                excluded_events=excluded_events,
                folded_app_focus=folded_app_focus,
                folded_noise_events=folded_noise,
                redactions=redactions,
                kept_items=kept_items,
                raw_chars=raw_chars,
                compacted_chars=compacted_chars,
                estimated_tokens=estimated_tokens,
                compression_ratio=round(compression_ratio, 4),
            ),
            source_event_ids=source_ids,
            has_signal=bool(kept_items > 0 or active_focus_sec >= 60.0),
        )

    # ---------------------------------------------------------------- layer 2
    def _build_focus(
        self,
        events: Sequence[Mapping[str, Any]],
        spans: Sequence[Mapping[str, Any]],
    ) -> tuple[str, float, int, Counter[str]]:
        folded_app_focus = 0
        app_focus_counter: Counter[str] = Counter()
        for event in events:
            if not _is_app_focus(event):
                continue
            folded_app_focus += 1
            payload = _payload(event)
            name = str(
                payload.get("app_name") or event.get("app") or ""
            ).strip()
            if name:
                app_focus_counter[name] += 1

        groups: dict[str, dict[str, Any]] = {}
        active_focus_sec = 0.0
        for span in spans:
            if self.privacy.should_exclude_span(span):
                continue
            if _truthy(span.get("is_idle")):
                continue
            duration = _span_duration(span)
            if duration <= 0:
                continue
            name = str(span.get("app_name") or span.get("app") or "").strip()
            if not name:
                continue
            active_focus_sec += duration
            if duration < self.config.min_span_duration_sec:
                continue
            group = groups.setdefault(
                name, {"duration": 0.0, "contexts": Counter()}
            )
            group["duration"] += duration
            context = str(
                span.get("context_key") or span.get("window_title") or ""
            ).strip()
            if context:
                group["contexts"][context] += duration

        parts: list[str] = []
        for name, group in sorted(
            groups.items(), key=lambda item: -item[1]["duration"]
        )[:6]:
            part = f"{name} {_fmt_duration(group['duration'])}"
            contexts = group["contexts"]
            if contexts:
                context = str(contexts.most_common(1)[0][0]).strip()
                context, _ = self.privacy.redact_text(context)
                context = " ".join(context.split())[:40]
                if context and context.casefold() != name.casefold():
                    part += f" ({context})"
            parts.append(part)

        if not parts and app_focus_counter:
            for name, count in app_focus_counter.most_common(6):
                parts.append(f"{name} x{count}")

        return " | ".join(parts), active_focus_sec, folded_app_focus, app_focus_counter

    # ---------------------------------------------------------------- layer 3
    def _build_browser(
        self, events: Sequence[Mapping[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[str], int]:
        entries: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        noise = 0
        for event in events:
            if _event_source(event) != "browser":
                continue
            payload = _payload(event)
            raw_url = str(payload.get("url") or "").strip()
            if not raw_url or _is_noisy_url(raw_url):
                noise += 1
                continue
            normalized = _normalize_url(raw_url)
            if not normalized:
                noise += 1
                continue

            entry = entries.get(normalized)
            if entry is None:
                entry = {
                    "url": normalized,
                    "domain": str(payload.get("domain") or "").strip()
                    or _domain_from_url(normalized),
                    "title": "",
                    "visits": 0,
                    "contents": [],
                    "first_ts": _int_or_none(event.get("ts")) or 0,
                }
                entries[normalized] = entry

            title = str(payload.get("title") or "").strip()
            if title and len(title) > len(entry["title"]):
                entry["title"] = title

            if _event_type(event) == "page_content":
                text = str(event.get("text_content") or "")
                if text.strip():
                    entry["contents"].append(text)
                if entry["visits"] == 0:
                    entry["visits"] = 1
            else:
                entry["visits"] += 1

        items: list[dict[str, Any]] = []
        haystacks: list[str] = []
        test_hosts = {h.lower() for h in self.config.test_hosts if h}
        for entry in entries.values():
            if entry["visits"] <= 0:
                entry["visits"] = 1
            domain_lc = str(entry["domain"] or "").lower()
            is_test_host = bool(
                domain_lc
                and any(
                    domain_lc == host
                    or domain_lc.startswith(host + ":")
                    or host.startswith(domain_lc + ":")
                    for host in test_hosts
                )
            )
            char_limit = (
                self.config.max_test_host_page_chars
                if is_test_host
                else self.config.max_page_content_chars
            )
            excerpt = _clean_page_content("\n".join(entry["contents"]), char_limit)
            entry["excerpt"] = excerpt
            items.append(
                {
                    "url": entry["url"],
                    "domain": entry["domain"],
                    "title": entry["title"],
                    "visits": entry["visits"],
                    "excerpt": excerpt,
                }
            )
            if entry["title"]:
                haystacks.append(_norm_text(entry["title"]))
            haystacks.append(_norm_text(entry["url"]))
        return items, haystacks, noise

    # ---------------------------------------------------------------- layer 4
    def _build_terminal(
        self, events: Sequence[Mapping[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[str], int]:
        items: list[dict[str, Any]] = []
        haystacks: list[str] = []
        noise = 0
        for event in events:
            if _event_source(event) != "terminal":
                continue
            payload = _payload(event)
            etype = _event_type(event)
            if etype in ("screen_ocr", "ax_text"):
                snippet = " ".join(str(event.get("text_content") or "").split())
                if not snippet:
                    continue
                if len(snippet) > 300:
                    snippet = snippet[:299].rstrip() + "…"
                label = f"[input] {snippet}"
                items.append(
                    {
                        "command": label,
                        "base": "[input]",
                        "count": 1,
                        "exit": None,
                        "last_exit": None,
                        "preserved": True,
                    }
                )
                haystacks.append(_norm_text(snippet))
                continue
            command = " ".join(
                str(payload.get("command") or event.get("text_content") or "").split()
            )
            if not command:
                continue
            if _is_nav_command(command):
                noise += 1
                continue

            exit_code = _int_or_none(payload.get("exit_code"))
            preserved = (
                exit_code is not None and exit_code != 0
            ) or _preserves_duplicates(command)
            base = _base_command(command)

            if not preserved and items and not items[-1]["preserved"]:
                last = items[-1]
                if last["command"] == command or last["base"] == base:
                    last["count"] += 1
                    last["last_exit"] = exit_code
                    haystacks.append(_norm_text(command))
                    continue

            items.append(
                {
                    "command": command,
                    "base": base,
                    "count": 1,
                    "exit": exit_code,
                    "last_exit": exit_code,
                    "preserved": preserved,
                }
            )
            haystacks.append(_norm_text(command))
        return items, haystacks, noise

    # ---------------------------------------------------------------- layer 5
    def _build_im(
        self, events: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        groups: "OrderedDict[tuple[str, str], dict[str, Any]]" = OrderedDict()
        for event in events:
            source = _event_source(event)
            etype = _event_type(event)
            if source == "terminal":
                continue
            if not (source == "im" or etype in ("screen_ocr", "ax_text")):
                continue
            payload = _payload(event)
            app = str(payload.get("app_name") or event.get("app") or "").strip()
            window = str(
                payload.get("window_title") or event.get("context_key") or ""
            ).strip()
            key = (app.casefold(), window.casefold())
            group = groups.get(key)
            if group is None:
                group = {
                    "header": f"{app} · {window}".strip(" ·") or "Screen",
                    "lines": [],
                    "chars": 0,
                    "first_ts": _int_or_none(event.get("ts")) or 0,
                }
                groups[key] = group

            remaining = self.config.max_im_group_chars - group["chars"]
            if remaining <= 0:
                continue
            for line in _extract_im_lines(str(event.get("text_content") or "")):
                if _is_duplicate_line(line, group["lines"]):
                    continue
                if len(line) > remaining:
                    line = line[: max(0, remaining - 1)].rstrip()
                    if line:
                        group["lines"].append(line + "…")
                    group["chars"] = self.config.max_im_group_chars
                    break
                group["lines"].append(line)
                group["chars"] += len(line) + 1
                remaining = self.config.max_im_group_chars - group["chars"]
                if remaining <= 0:
                    break

        return [
            {"header": group["header"], "lines": group["lines"]}
            for group in groups.values()
            if group["lines"]
        ]

    # ---------------------------------------------------------------- layer 4b
    def _build_clipboard_and_other(
        self,
        events: Sequence[Mapping[str, Any]],
        haystacks: Sequence[str],
    ) -> tuple[list[str], int, int]:
        items: list[str] = []
        seen: set[str] = set()
        noise = 0
        other = 0
        known_sources = {"browser", "terminal", "clipboard", "im"}
        for event in events:
            source = _event_source(event)
            if source == "clipboard":
                text = " ".join(str(event.get("text_content") or "").split())
                if len(text) < self.config.min_clipboard_chars:
                    noise += 1
                    continue
                text = text[: self.config.max_clipboard_chars].rstrip()
                normalized = _norm_text(text)
                if not normalized or normalized in seen:
                    noise += 1
                    continue
                if any(haystack and normalized in haystack for haystack in haystacks):
                    noise += 1
                    continue
                seen.add(normalized)
                items.append(text)
                continue

            if (
                _is_app_focus(event)
                or source in known_sources
                or _event_type(event) == "screen_ocr"
            ):
                continue
            text = " ".join(str(event.get("text_content") or "").split())
            if text:
                other += 1
        return items, noise, other

    # ---------------------------------------------------------------- packing
    def _render_terminal(self, item: Mapping[str, Any]) -> str:
        line = f"$ {item['command']}"
        count = int(item.get("count") or 1)
        if count > 1:
            last_exit = item.get("last_exit")
            exit_text = "?" if last_exit is None else str(last_exit)
            line += f" (x{count}, last exit={exit_text})"
        else:
            exit_code = item.get("exit")
            if exit_code not in (None, 0):
                line += f" [exit={exit_code}]"
        return line

    def _render_browser(self, item: Mapping[str, Any]) -> str:
        domain = str(item.get("domain") or "").strip()
        title = str(item.get("title") or "").strip()
        visits = int(item.get("visits") or 1)
        label = f"{domain} — {title}" if title else domain
        count = f"{visits} visits" if visits != 1 else "1 visit"
        block = f"- {label} ({count})"
        excerpt = str(item.get("excerpt") or "").strip()
        if excerpt:
            block += "\n  " + excerpt.replace("\n", "\n  ")
        return block

    def _render(self, state: Mapping[str, Any]) -> str:
        sections: list[str] = []

        focus = str(state.get("focus") or "").strip()
        if focus:
            sections.append("## Focus Summary\n" + focus)

        terminal = list(state.get("terminal") or [])
        if terminal:
            sections.append("## Terminal Activity\n" + "\n".join(terminal))

        browser = list(state.get("browser") or [])
        if browser:
            sections.append(
                "## Browser Research\n"
                + "\n".join(self._render_browser(item) for item in browser)
            )

        im_blocks: list[str] = []
        for group in state.get("im") or []:
            lines = group.get("lines") or []
            if not lines:
                continue
            body = "\n".join("  " + line for line in lines)
            im_blocks.append(f"[{group['header']}]\n{body}")
        if im_blocks:
            sections.append(
                "## IM Conversations (Screen OCR; passive unless user spoke or followed up)\n"
                + "\n\n".join(im_blocks)
            )

        clipboard = list(state.get("clipboard") or [])
        if clipboard:
            sections.append(
                "## Clipboard Snippets\n"
                + "\n".join("- " + item for item in clipboard)
            )

        return "\n\n".join(sections)

    def _pack(self, state: dict[str, Any]) -> str:
        """Render and trim sections until the token budget is respected."""
        budget = max(0, int(self.config.max_token_budget))
        prompt = self._render(state)
        guard = 0
        while estimate_tokens(prompt) > budget and guard < 10000:
            guard += 1

            # 1. Clipboard is the lowest-value section.
            if state["clipboard"]:
                state["clipboard"].pop(0)
                prompt = self._render(state)
                continue

            # 2. Shrink browser page excerpts before dropping titles.
            excerpt_item = next(
                (item for item in state["browser"] if item.get("excerpt")),
                None,
            )
            if excerpt_item is not None:
                excerpt = str(excerpt_item["excerpt"])
                shortened = excerpt[: max(0, len(excerpt) // 2)].rstrip()
                excerpt_item["excerpt"] = "" if shortened == excerpt else shortened
                prompt = self._render(state)
                continue

            # 3. Drop the oldest IM lines, one at a time.
            dropped_im = False
            for group in state["im"]:
                if group["lines"]:
                    group["lines"].pop(0)
                    dropped_im = True
                    break
            if dropped_im:
                prompt = self._render(state)
                continue

            # 4. Drop the oldest terminal items.
            if state["terminal"]:
                state["terminal"].pop(0)
                prompt = self._render(state)
                continue

            # 5. Drop the oldest browser entries.
            if state["browser"]:
                state["browser"].pop(0)
                prompt = self._render(state)
                continue

            # 6. Finally shrink the focus summary.
            if state["focus"]:
                focus_text = str(state["focus"])
                shortened = focus_text[: max(0, len(focus_text) // 2)].rstrip()
                state["focus"] = "" if shortened == focus_text else shortened
                prompt = self._render(state)
                continue

            break

        if estimate_tokens(prompt) > budget:
            prompt = _truncate_to_tokens(prompt, budget)
        return prompt

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def _chunk_bounds(
        events: Sequence[Mapping[str, Any]],
        spans: Sequence[Mapping[str, Any]],
    ) -> tuple[int, int]:
        event_ts = [
            value
            for value in (_int_or_none(event.get("ts")) for event in events)
            if value is not None
        ]
        if event_ts:
            return min(event_ts), max(event_ts)
        starts = [
            value
            for value in (_int_or_none(span.get("start_ts")) for span in spans)
            if value is not None
        ]
        ends = [
            value
            for value in (_int_or_none(span.get("end_ts")) for span in spans)
            if value is not None
        ]
        if starts or ends:
            return (min(starts) if starts else 0), (
                max(ends) if ends else (max(starts) if starts else 0)
            )
        return 0, 0

    def _infer_project(
        self,
        events: Sequence[Mapping[str, Any]],
        spans: Sequence[Mapping[str, Any]],
    ) -> str:
        for event in events:
            payload = _payload(event)
            for key in ("git_repo", "project", "repo"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        for event in events:
            if _event_source(event) == "terminal":
                context = str(event.get("context_key") or "").strip()
                if context:
                    return context
        for span in spans:
            if self.privacy.should_exclude_span(span) or _truthy(span.get("is_idle")):
                continue
            context = str(span.get("context_key") or "").strip()
            if context:
                return context
        return ""


def _truncate_to_tokens(text: str, budget: int) -> str:
    """Hard-truncate *text* so ``estimate_tokens`` stays within *budget*."""
    if budget <= 0:
        return ""
    if estimate_tokens(text) <= budget:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if estimate_tokens(text[:mid]) <= budget:
            low = mid
        else:
            high = mid - 1
    truncated = text[:low].rstrip()
    while truncated and estimate_tokens(truncated + "…") > budget:
        truncated = truncated[: -max(1, len(truncated) // 10)].rstrip()
    if not truncated:
        return ""
    return truncated + "…"