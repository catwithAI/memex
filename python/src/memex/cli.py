"""``memex`` command-line interface (stateless, script-friendly)."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Sequence

from .config import (
    Config,
    load_config,
    load_digestion_config,
    load_user_config,
)
from .memory_store import MemoryStore
from .raw_store import RawStore
from .scheduler import get_schedule_status, install_schedules, uninstall_schedules
from .util import now_ms
from .worker import (
    DEFAULT_L2_LIMIT,
    DEFAULT_SCAN_LIMIT,
    ConsolidationWorker,
    DigestWorker,
)

HOUR_MS = 60 * 60 * 1000
OCR_FLUSH_TIMEOUT = 5.0


def _fmt_ts(ts: int | None) -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_clock(ts: int | None) -> str:
    if ts is None:
        return "--:--"
    return datetime.fromtimestamp(ts / 1000).strftime("%H:%M")


def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _memory_counts(config: Config) -> dict[str, int] | None:
    if not config.memory_db_path.exists():
        return None
    store = MemoryStore(config.memory_db_path)
    try:
        return store.get_counts()
    finally:
        store.close()


def _memory_snapshot(config: Config) -> dict[str, Any] | None:
    """Open ``memory.db`` once and collect counts, cursors and recent runs."""
    if not config.memory_db_path.exists():
        return None
    store = MemoryStore(config.memory_db_path)
    try:
        return {
            "counts": store.get_counts(),
            "cursors": {
                "events": store.get_cursor("events"),
                "l2_sessions": store.get_cursor("l2_sessions"),
            },
            "recent_digest_runs": store.get_recent_digest_runs(limit=5),
        }
    finally:
        store.close()


def _compression_summary(raw_chars: int, compacted_chars: int, ratio: float) -> str:
    return (
        f"raw_chars {raw_chars} -> compacted_chars {compacted_chars} "
        f"(ratio {ratio * 100:.1f}% saved)"
    )


def _token_summary(prompt_tokens: int, completion_tokens: int, model: str) -> str:
    total = prompt_tokens + completion_tokens
    parts: list[str] = []
    if total:
        parts.append(
            f"{total} tokens (prompt {prompt_tokens}, completion {completion_tokens})"
        )
    if model:
        parts.append(f"model {model}")
    return ", ".join(parts)


# ----------------------------------------------------------------- commands
def cmd_status(args: argparse.Namespace) -> int:
    config = load_config()
    status = RawStore(config.raw_db_path).get_status()
    snapshot = _memory_snapshot(config)
    memory_counts = snapshot["counts"] if snapshot is not None else None
    cursors = (
        snapshot["cursors"]
        if snapshot is not None
        else {"events": 0, "l2_sessions": 0}
    )
    recent_runs = snapshot["recent_digest_runs"] if snapshot is not None else []
    latest_l1 = next(
        (run for run in recent_runs if run.get("run_type") == "l1"), None
    )
    payload = {
        **status,
        "data_dir": str(config.data_dir),
        "memory_db_path": str(config.memory_db_path),
        "memory_db_exists": config.memory_db_path.exists(),
        "socket_path": str(config.socket_path),
        "http_port": config.http_port,
        "memory": memory_counts,
        "cursors": cursors,
        "l1_cursor": cursors["events"],
        "l2_cursor": cursors["l2_sessions"],
        "recent_digest_runs": recent_runs,
        "latest_digest_run": latest_l1,
    }
    if getattr(args, "json", False):
        _print_json(payload)
        return 0

    print("Memex status")
    print(f"  data dir      : {config.data_dir}")
    print(f"  raw.db        : {config.raw_db_path} "
          f"({'ok' if status['exists'] else 'missing'})")
    print(f"  memory.db     : {config.memory_db_path} "
          f"({'ok' if config.memory_db_path.exists() else 'missing'})")
    print(f"  socket        : {config.socket_path}")
    print(f"  http port     : {config.http_port}")
    print(f"  events        : {status['events']}")
    print(f"  activity spans: {status['spans']}")
    frames = status["media_frames_by_status"]
    print(
        f"  media frames  : {status['media_frames']} "
        f"(pending {frames['pending']}, done {frames['done']}, "
        f"failed {frames['failed']}, expired {frames['expired']})"
    )
    print(f"  earliest      : {_fmt_ts(status['earliest_ts'])}")
    print(f"  latest        : {_fmt_ts(status['latest_ts'])}")
    if memory_counts is not None:
        print(f"  sessions      : {memory_counts['sessions']}")
        print(f"  memories      : {memory_counts['memories']}")
        print(f"  patterns      : {memory_counts['patterns']}")
    print(
        f"  cursors       : L1 events {cursors['events']}, "
        f"L2 l2_sessions {cursors['l2_sessions']}"
    )
    if latest_l1 is None:
        print("  last digest   : none yet")
    else:
        ratio = float(latest_l1.get("compression_ratio") or 0.0)
        print(
            f"  last digest   : L1 {latest_l1.get('status') or 'ok'} "
            f"{_fmt_ts(latest_l1.get('started_ts'))} · "
            f"{_compression_summary(int(latest_l1.get('raw_chars') or 0), int(latest_l1.get('compacted_chars') or 0), ratio)}"
            f" · model {latest_l1.get('model') or 'unknown'}"
        )
    return 0


def cmd_timeline(args: argparse.Namespace) -> int:
    config = load_config()
    end_ts = now_ms()
    start_ts = end_ts - int(float(args.hours) * HOUR_MS)
    timeline = RawStore(config.raw_db_path).get_timeline(
        start_ts, end_ts, limit=args.limit
    )
    if args.json:
        _print_json(timeline)
        return 0

    print(f"Timeline ({_fmt_ts(start_ts)} → {_fmt_ts(end_ts)})")
    if not timeline["spans"]:
        print("  no activity recorded in this window")
        return 0
    for span in timeline["spans"]:
        title = span["window_title"] or span["context_key"] or span["app_name"] or span["app"]
        idle = " [idle]" if span["is_idle"] else ""
        print(
            f"  {_fmt_clock(span['start_ts'])}–{_fmt_clock(span['end_ts'])} "
            f"{_fmt_duration(span['duration_sec']):>7}  "
            f"{span['app_name'] or span['app']:<20.20}  {title[:60]}{idle}"
        )
    summary = timeline["summary"]
    print(
        f"  {summary['span_count']} spans, "
        f"active {_fmt_duration(summary['active_duration_sec'])}, "
        f"idle {_fmt_duration(summary['idle_duration_sec'])}"
    )
    if summary["top_apps"]:
        tops = ", ".join(
            f"{item['name']} ({_fmt_duration(item['duration_sec'])})"
            for item in summary["top_apps"][:5]
        )
        print(f"  top apps: {tops}")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    config = load_config()
    query = " ".join(args.query).strip()
    results = RawStore(config.raw_db_path).search_raw(
        query, source=args.source, limit=args.limit
    )
    if args.json:
        _print_json(results)
        return 0

    print(f"Search {query!r}: {len(results)} result(s)")
    for event in results:
        text = " ".join(event["text_content"].split())[:110]
        print(
            f"  {_fmt_ts(event['ts'])}  [{event['source']}/{event['event_type']}] "
            f"{event['context_key'] or event['app']}  {text}"
        )
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    config = load_config()
    end_ts = now_ms()
    start_ts = end_ts - int(float(args.hours) * HOUR_MS)
    stats = RawStore(config.raw_db_path).get_behavior_stats(
        start_ts, end_ts, group_by=args.group_by
    )
    if args.json:
        _print_json(stats)
        return 0

    print(
        f"Behavior stats ({_fmt_ts(start_ts)} → {_fmt_ts(end_ts)}, "
        f"by {stats['group_by']})"
    )
    print(
        f"  spans {stats['span_count']}, active "
        f"{_fmt_duration(stats['active_duration_sec'])}, idle "
        f"{_fmt_duration(stats['idle_duration_sec'])}"
    )
    for group in stats["groups"]:
        print(
            f"  {group['name'] or group['key']:<28.28} "
            f"{_fmt_duration(group['duration_sec']):>8}  "
            f"{group['share'] * 100:5.1f}%  ({group['span_count']} spans)"
        )
    if stats["top_commands"]:
        print("  top commands:")
        for item in stats["top_commands"]:
            print(f"    {item['count']:>3}× {item['command']}")
    if stats["top_domains"]:
        print("  top domains:")
        for item in stats["top_domains"]:
            print(f"    {item['count']:>3}× {item['domain']}")
    return 0


def cmd_digest(args: argparse.Namespace) -> int:
    config = load_config()
    # A dry run must not create memory.db merely to preview a digest.
    if args.dry_run and not config.memory_db_path.exists():
        memory = MemoryStore(":memory:")
    else:
        memory = MemoryStore(config.memory_db_path)
    worker = DigestWorker(
        raw_store=RawStore(config.raw_db_path),
        memory_store=memory,
    )
    try:
        result = worker.run(
            dry_run=args.dry_run,
            limit=args.limit,
            settle_minutes=getattr(args, "settle_minutes", None),
            profile_override=getattr(args, "profile", None),
        )
    finally:
        worker.memory.close()

    if args.json:
        _print_json(result.as_dict())
        return 0

    mode = "dry run" if result.dry_run else "digest"
    print(f"Memex {mode} (summarizer: {result.summarizer})")
    if result.status != "ok":
        detail = f" ({result.error})" if result.error else ""
        print(f"  status       : {result.status}{detail}")
    print(f"  cursor       : {result.cursor_before} → {result.cursor_after}")
    print(f"  events       : {result.events_scanned}")
    print(
        f"  chunks       : {result.chunks} "
        f"({result.unsettled_chunks} unsettled, "
        f"{result.skipped_empty_chunks} empty skipped)"
    )
    print(f"  sessions     : {result.sessions_created} written")
    print(f"  patterns     : {result.patterns_written} written")
    print(
        "  compression  : "
        + _compression_summary(
            result.raw_chars, result.compacted_chars, result.compression_ratio
        )
    )
    tokens = _token_summary(
        result.prompt_tokens, result.completion_tokens, result.model_used
    )
    if tokens:
        print(f"  tokens       : {tokens}")
    if getattr(args, "show_compaction", False):
        _print_compaction(result.compaction)
    if result.dry_run and result.summaries:
        print("  preview:")
        for summary in result.summaries[:5]:
            print(f"    - {summary['title']}")
    return 0


def _print_compaction(compaction: Sequence[dict[str, Any]]) -> None:
    if not compaction:
        print("  compaction   : no settled chunks")
        return
    print("  compaction   :")
    for index, entry in enumerate(compaction, start=1):
        stats = entry.get("stats") or {}
        project = entry.get("project") or "-"
        signal = "" if entry.get("has_signal", True) else " [no signal]"
        print(
            f"    #{index} [{project}]{signal} "
            f"{_fmt_ts(entry.get('start_ts'))} → "
            f"{_fmt_ts(entry.get('end_ts'))}"
        )
        print(
            f"       raw_events: {stats.get('raw_events', 0)}, "
            f"excluded: {stats.get('excluded_events', 0)}, "
            f"folded_app_focus: {stats.get('folded_app_focus', 0)}, "
            f"redactions: {stats.get('redactions', 0)}"
        )
        ratio = float(stats.get("compression_ratio") or 0.0)
        print(
            f"       raw_chars: {stats.get('raw_chars', 0)} -> "
            f"compacted_chars: {stats.get('compacted_chars', 0)} "
            f"(compression_ratio: {ratio * 100:.1f}%), "
            f"estimated_tokens: {stats.get('estimated_tokens', 0)}"
        )
        preview = " ".join(str(entry.get("prompt_preview") or "").split())
        if preview:
            print(f"       prompt_preview: {preview[:240]}")


def cmd_consolidate(args: argparse.Namespace) -> int:
    config = load_config()
    # A dry run must not create memory.db merely to preview consolidation.
    if args.dry_run and not config.memory_db_path.exists():
        memory = MemoryStore(":memory:")
    else:
        memory = MemoryStore(config.memory_db_path)
    try:
        worker = ConsolidationWorker(memory_store=memory)
        result = worker.run(
            dry_run=args.dry_run,
            limit=args.limit,
            profile_override=getattr(args, "profile", None),
        )
    finally:
        memory.close()

    if args.json:
        _print_json(result.as_dict())
        return 0

    mode = "dry run" if result.dry_run else "consolidate"
    print(f"Memex {mode} (status: {result.status})")
    if result.error:
        print(f"  error        : {result.error}")
    print(f"  cursor       : {result.cursor_before} → {result.cursor_after}")
    print(f"  sessions     : {result.sessions_processed} processed")
    print(
        f"  memories     : +{result.memories_added} added, "
        f"{result.memories_updated} updated, "
        f"{result.memories_deprecated} deprecated, "
        f"{result.memories_skipped} skipped"
    )
    print(f"  patterns     : {result.patterns_written} written")
    title = str(result.daily_digest.get("title") or "").strip()
    if title:
        print(f"  daily digest : {title}")
    report_path = getattr(result, "report_path", "")
    if report_path:
        print(f"  report       : {report_path}")
    tokens = _token_summary(
        result.prompt_tokens, result.completion_tokens, result.model_used
    )
    if tokens:
        print(f"  tokens       : {tokens}")
    if result.dry_run and result.memory_operations:
        print("  operations:")
        for operation in result.memory_operations[:10]:
            print(
                f"    - {operation.get('op')} "
                f"{operation.get('category')}/{operation.get('key')}"
            )
    return 0


def cmd_schedule(args: argparse.Namespace) -> int:
    config = load_config()
    action = args.action
    if action == "install":
        digestion = load_digestion_config(load_user_config(config.config_path))
        payload = install_schedules(config, digestion_config=digestion)
    elif action == "status":
        payload = get_schedule_status(config)
    elif action == "uninstall":
        payload = uninstall_schedules()
    else:  # pragma: no cover - argparse choices prevent this
        print(f"memex schedule: unknown action {action!r}", file=sys.stderr)
        return 2

    if getattr(args, "json", False):
        _print_json(payload)
        return 0

    if action == "install":
        _print_schedule_install(payload)
    elif action == "status":
        _print_schedule_status(payload)
    else:
        _print_schedule_uninstall(payload)
    return 0


def _print_schedule_install(payload: dict[str, Any]) -> None:
    print("Memex schedule install")
    print(f"  launch agents : {payload.get('launch_agents_dir', '-')}")
    labels = payload.get("labels") or []
    loaded = set(payload.get("loaded_labels") or [])
    paths = payload.get("plist_paths") or {}
    for label in labels:
        state = "loaded" if label in loaded else "not loaded"
        print(f"  {label} : {paths.get(label, '-')} ({state})")
    print(
        f"  cadence       : L1 every {payload.get('interval_sec')}s, "
        f"L2 daily at {int(payload.get('l2_hour', 0)):02d}:"
        f"{int(payload.get('l2_minute', 0)):02d}"
    )
    for error in payload.get("errors") or []:
        print(f"  warning       : {error}")


def _print_schedule_status(payload: dict[str, Any]) -> None:
    print("Memex schedule status")
    print(f"  data dir      : {payload.get('data_dir', '-')}")
    print(f"  launch agents : {payload.get('launch_agents_dir', '-')}")
    schedules = payload.get("schedules") or {}
    for label, info in schedules.items():
        installed = "installed" if info.get("installed") else "missing"
        loaded = "loaded" if info.get("loaded") else "not loaded"
        cadence = info.get("cadence") or "-"
        print(f"  {label} : {installed}, {loaded}, {cadence}, {info.get('path', '-')}")
        if info.get("error"):
            print(f"    error       : {info['error']}")


def _print_schedule_uninstall(payload: dict[str, Any]) -> None:
    print("Memex schedule uninstall")
    print(f"  launch agents : {payload.get('launch_agents_dir', '-')}")
    print(f"  removed       : {len(payload.get('removed') or [])} plist(s)")
    for path in payload.get("removed") or []:
        print(f"    {path}")
    missing = payload.get("missing") or []
    if missing:
        print(f"  not found     : {len(missing)} plist(s)")
    for error in payload.get("errors") or []:
        print(f"  warning       : {error}")


def cmd_ocr_flush(args: argparse.Namespace) -> int:
    """Ask the daemon to OCR any pending media frames right now."""
    config = load_config()
    port = args.port if getattr(args, "port", None) is not None else config.http_port
    if not 0 < int(port) < 65536:
        print(f"memex ocr-flush: invalid port {port}", file=sys.stderr)
        return 2

    url = f"http://127.0.0.1:{int(port)}/v1/ocr/flush"
    request = urllib.request.Request(url, data=b"", method="POST")
    try:
        with urllib.request.urlopen(request, timeout=OCR_FLUSH_TIMEOUT) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace").strip()
        message = f"memex ocr-flush: daemon returned HTTP {exc.code}"
        print(message + (f": {detail}" if detail else ""), file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError) as exc:
        print(
            f"memex ocr-flush: daemon unreachable at {url} "
            f"({getattr(exc, 'reason', exc)}); is it running?",
            file=sys.stderr,
        )
        return 1

    try:
        payload = json.loads(body) if body.strip() else {}
    except json.JSONDecodeError:
        print(body.strip())
        return 0
    _print_json(payload)
    return 0


# ------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memex", description="Personal activity memory: CLI over raw.db/memory.db"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    status = subparsers.add_parser("status", help="show dataset status")
    status.add_argument("--json", action="store_true", help="emit JSON")
    status.set_defaults(func=cmd_status)

    timeline = subparsers.add_parser("timeline", help="show recent activity spans")
    timeline.add_argument("--hours", type=float, default=24, help="lookback hours (default 24)")
    timeline.add_argument("--limit", type=int, default=100, help="max spans (default 100)")
    timeline.add_argument("--json", action="store_true", help="emit JSON")
    timeline.set_defaults(func=cmd_timeline)

    search = subparsers.add_parser("search", help="full-text search raw events")
    search.add_argument("query", nargs="+", help="query text")
    search.add_argument("--source", default=None, help="filter by event source")
    search.add_argument("--limit", type=int, default=20, help="max results (default 20)")
    search.add_argument("--json", action="store_true", help="emit JSON")
    search.set_defaults(func=cmd_search)

    stats = subparsers.add_parser("stats", help="aggregate behavior stats")
    stats.add_argument("--hours", type=float, default=24, help="lookback hours (default 24)")
    stats.add_argument(
        "--group-by", choices=("app", "context"), default="app", help="grouping key"
    )
    stats.add_argument("--json", action="store_true", help="emit JSON")
    stats.set_defaults(func=cmd_stats)

    digest = subparsers.add_parser("digest", help="run the cold-path digestion pass")
    digest.add_argument("--dry-run", action="store_true", help="preview without writing")
    digest.add_argument(
        "--limit", type=int, default=DEFAULT_SCAN_LIMIT, help="max events to scan"
    )
    digest.add_argument(
        "--show-compaction",
        action="store_true",
        help="print per-chunk compaction breakdown and prompt preview",
    )
    digest.add_argument(
        "--settle-minutes",
        type=int,
        default=None,
        help="override the settle window in minutes (0 disables it)",
    )
    digest.add_argument(
        "--profile", default=None, help="override the LLM profile name"
    )
    digest.add_argument("--json", action="store_true", help="emit JSON")
    digest.set_defaults(func=cmd_digest)

    consolidate = subparsers.add_parser(
        "consolidate", help="run the daily L2 memory consolidation pass"
    )
    consolidate.add_argument(
        "--dry-run", action="store_true", help="preview without writing"
    )
    consolidate.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_L2_LIMIT,
        help=f"max sessions to scan (default {DEFAULT_L2_LIMIT})",
    )
    consolidate.add_argument(
        "--profile", default=None, help="override the LLM profile name"
    )
    consolidate.add_argument("--json", action="store_true", help="emit JSON")
    consolidate.set_defaults(func=cmd_consolidate)

    schedule = subparsers.add_parser(
        "schedule", help="install, inspect or remove LaunchAgent schedules"
    )
    schedule.add_argument(
        "action", choices=("install", "status", "uninstall"), help="schedule action"
    )
    schedule.add_argument("--json", action="store_true", help="emit JSON")
    schedule.set_defaults(func=cmd_schedule)

    ocr_flush = subparsers.add_parser(
        "ocr-flush", help="ask the daemon to OCR pending media frames now"
    )
    ocr_flush.add_argument(
        "--port",
        type=int,
        default=None,
        help="daemon HTTP port (default MEMEX_HTTP_PORT or 41937)",
    )
    ocr_flush.set_defaults(func=cmd_ocr_flush)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:  # pragma: no cover
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())