"""Configuration and runtime path resolution for Memex.

Everything lives under ``MEMEX_DATA_DIR`` (default ``~/.memex``).  The daemon
owns ``raw.db``; the Python side owns ``memory.db``.  Both the Unix socket and
the HTTP port belong to the daemon but are resolved here so that CLI/MCP users
can display or connect to them consistently.

An optional ``<data_dir>/config.json`` file can tune LLM profiles and the
digestion cadence; environment variables always win over the file so existing
``MEMEX_LLM_*``-based deployments keep working unchanged.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

DEFAULT_HTTP_PORT = 41937
DEFAULT_DATA_DIRNAME = ".memex"

ENV_DATA_DIR = "MEMEX_DATA_DIR"
ENV_HTTP_PORT = "MEMEX_HTTP_PORT"

ENV_LLM_API_KEY = "MEMEX_LLM_API_KEY"
ENV_LLM_BASE_URL = "MEMEX_LLM_BASE_URL"
ENV_LLM_MODEL = "MEMEX_LLM_MODEL"

DEFAULT_LLM_TIMEOUT = 60.0


def resolve_data_dir(env: Mapping[str, str] | None = None) -> Path:
    """Resolve the runtime data directory, expanding ``~`` and env vars."""
    env = os.environ if env is None else env
    raw = (env.get(ENV_DATA_DIR) or "").strip()
    if not raw:
        return Path.home() / DEFAULT_DATA_DIRNAME
    return Path(os.path.expandvars(raw)).expanduser()


def resolve_http_port(env: Mapping[str, str] | None = None) -> int:
    """Resolve the daemon HTTP port, falling back to the default."""
    env = os.environ if env is None else env
    raw = (env.get(ENV_HTTP_PORT) or "").strip()
    if not raw:
        return DEFAULT_HTTP_PORT
    try:
        port = int(raw)
    except ValueError:
        return DEFAULT_HTTP_PORT
    if not (0 < port < 65536):
        return DEFAULT_HTTP_PORT
    return port


@dataclass(frozen=True, slots=True)
class Config:
    """Resolved runtime configuration.

    >>> Config(data_dir=Path("/tmp/memex")).raw_db_path
    PosixPath('/tmp/memex/raw.db')
    """

    data_dir: Path
    http_port: int = DEFAULT_HTTP_PORT

    def __post_init__(self) -> None:
        object.__setattr__(self, "data_dir", Path(self.data_dir).expanduser())

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        return cls(data_dir=resolve_data_dir(env), http_port=resolve_http_port(env))

    @property
    def raw_db_path(self) -> Path:
        return self.data_dir / "raw.db"

    @property
    def memory_db_path(self) -> Path:
        return self.data_dir / "memory.db"

    @property
    def socket_path(self) -> Path:
        return self.data_dir / "memex.sock"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def daemon_log_path(self) -> Path:
        return self.data_dir / "daemon.log"

    @property
    def config_path(self) -> Path:
        """Path of the optional user configuration file."""
        return self.data_dir / "config.json"

    @property
    def reports_dir(self) -> Path:
        """Default directory for optional L2 HTML daily reports."""
        return self.data_dir / "reports"

    def ensure_data_dir(self) -> Path:
        """Create the data directory (and media dir) if missing."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        return self.data_dir


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Convenience wrapper around :meth:`Config.from_env`."""
    return Config.from_env(env)


# --------------------------------------------------------------------- user file
def load_user_config(config_path: Path | None = None) -> dict[str, Any]:
    """Read ``<data_dir>/config.json``; return ``{}`` when absent or invalid.

    The loader is deliberately forgiving: a corrupt or unreadable file must
    never prevent the daemon, CLI or MCP server from starting.
    """
    path = Path(config_path) if config_path is not None else load_config().config_path
    try:
        raw = path.read_text(encoding="utf-8")
        value = json.loads(raw)
    except (OSError, TypeError, ValueError):
        return {}
    return dict(value) if isinstance(value, dict) else {}


# ------------------------------------------------------------------ LLM config
@dataclass(slots=True)
class LLMProfile:
    """A single OpenAI-compatible endpoint profile."""

    name: str
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    api_key_env: str = ""
    timeout: float = DEFAULT_LLM_TIMEOUT
    max_retries: int = 2
    extra_headers: dict[str, str] = field(default_factory=dict)

    def resolve_api_key(self, env: Mapping[str, str] | None = None) -> str:
        """Return the inline key, else the value of ``api_key_env``."""
        if self.api_key:
            return self.api_key.strip()
        if not self.api_key_env:
            return ""
        source = os.environ if env is None else env
        return (source.get(self.api_key_env) or "").strip()


@dataclass(slots=True)
class LLMConfig:
    """Ordered LLM profiles plus the model preference lists per tier."""

    profiles: dict[str, LLMProfile] = field(default_factory=dict)
    l1_models: tuple[str, ...] = ()
    l2_models: tuple[str, ...] = ()
    vlm_models: tuple[str, ...] = ()
    default_timeout: float = DEFAULT_LLM_TIMEOUT


@dataclass(slots=True)
class DigestionConfig:
    """Cadence and chunking knobs for the cold-path digest worker."""

    settle_minutes: int = 10
    max_chunk_minutes: int = 90
    max_token_budget: int = 3500
    l1_interval_sec: int = 3600
    l2_hour: int = 23
    l2_minute: int = 30
    raw_retention_days: int = 3


@dataclass(slots=True)
class DailyReportConfig:
    """Optional HTML daily report generated after a successful L2 run."""

    enabled: bool = False
    output_dir: Path | None = None
    template_path: Path | None = None
    auto_open: bool = False

    def resolved_output_dir(self, config: Config | None = None) -> Path:
        if self.output_dir is not None:
            return self.output_dir
        return (config or load_config()).reports_dir


@dataclass(slots=True)
class ContextConfig:
    """Optional user role and test/evaluation environment hints for L1/L2."""

    user_context: str = ""
    test_hosts: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.user_context and not self.test_hosts

    def to_prompt_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if self.user_context:
            data["user_context"] = self.user_context
        if self.test_hosts:
            data["test_hosts"] = list(self.test_hosts)
        return data

    def format_prompt_block(self) -> str:
        if self.is_empty:
            return ""
        lines = ["User & environment context:"]
        if self.user_context:
            lines.append(f"- User focus/role: {self.user_context}")
        if self.test_hosts:
            hosts = ", ".join(self.test_hosts)
            lines.append(
                "- Development/test/evaluation hosts (activity on these hosts "
                "is usually testing, debugging, or running benchmark/eval "
                f"cases rather than the user's real business tasks): {hosts}"
            )
        return "\n".join(lines)


def _as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def _as_float(value: Any, default: float) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if result > 0 else default


def _as_int(value: Any, default: int, *, minimum: int | None = None) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default
    if minimum is not None and result < minimum:
        return default
    return result


def _as_name_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, Sequence):
        return ()
    names: list[str] = []
    for item in value:
        name = _as_str(item)
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _build_profile(
    name: str,
    raw: Any,
    default_timeout: float,
    fallback: LLMProfile | None = None,
) -> LLMProfile | None:
    if isinstance(raw, str):
        raw = {"base_url": raw}
    if not isinstance(raw, Mapping):
        return None
    extra = raw.get("extra_headers")
    if not isinstance(extra, Mapping):
        extra_headers: dict[str, str] = {}
    else:
        extra_headers = {
            _as_str(key): _as_str(value)
            for key, value in extra.items()
            if _as_str(key)
        }
    base = fallback
    return LLMProfile(
        name=name,
        base_url=_as_str(raw.get("base_url"), base.base_url if base else ""),
        model=_as_str(raw.get("model"), base.model if base else ""),
        api_key=_as_str(raw.get("api_key"), base.api_key if base else ""),
        api_key_env=_as_str(raw.get("api_key_env"), base.api_key_env if base else ""),
        timeout=_as_float(
            raw.get("timeout"), base.timeout if base else default_timeout
        ),
        max_retries=_as_int(
            raw.get("max_retries"), base.max_retries if base else 2, minimum=0
        ),
        extra_headers=extra_headers
        or (dict(base.extra_headers) if base is not None else {}),
    )


def load_llm_config(
    user_cfg: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> LLMConfig:
    """Merge ``config.json`` LLM settings with ``MEMEX_LLM_*`` overrides.

    Environment variables create (or update) an ``"env"`` profile which is
    placed first in both tiers, so the historical env-only setup continues to
    work without a config file.
    """
    env = os.environ if env is None else env
    base_cfg: Mapping[str, Any] = user_cfg if isinstance(user_cfg, Mapping) else {}
    raw_llm = base_cfg.get("llm")
    if not isinstance(raw_llm, Mapping):
        raw_llm = {}

    default_timeout = _as_float(
        raw_llm.get("default_timeout"), DEFAULT_LLM_TIMEOUT
    )

    profiles: dict[str, LLMProfile] = {}
    raw_profiles = raw_llm.get("profiles")
    if isinstance(raw_profiles, Mapping):
        for name, raw in raw_profiles.items():
            name_text = _as_str(name)
            if not name_text:
                continue
            profile = _build_profile(name_text, raw, default_timeout)
            if profile is not None:
                profiles[name_text] = profile
    elif isinstance(raw_profiles, list):
        for raw in raw_profiles:
            if not isinstance(raw, Mapping):
                continue
            name_text = _as_str(raw.get("name"))
            if not name_text:
                continue
            profile = _build_profile(name_text, raw, default_timeout)
            if profile is not None:
                profiles[name_text] = profile

    env_api_key = _as_str(env.get(ENV_LLM_API_KEY))
    env_base_url = _as_str(env.get(ENV_LLM_BASE_URL))
    env_model = _as_str(env.get(ENV_LLM_MODEL))
    if env_api_key or env_base_url or env_model:
        existing = profiles.get("env")
        env_values: dict[str, Any] = {}
        if env_base_url:
            env_values["base_url"] = env_base_url
        if env_model:
            env_values["model"] = env_model
        if env_api_key:
            env_values["api_key"] = env_api_key
        built = _build_profile(
            "env",
            env_values,
            default_timeout,
            fallback=existing,
        )
        if built is not None:
            profiles["env"] = built

    l1_models = _as_name_tuple(raw_llm.get("l1_models"))
    l2_models = _as_name_tuple(raw_llm.get("l2_models"))
    vlm_models = _as_name_tuple(raw_llm.get("vlm_models"))
    if not l1_models:
        l1_models = tuple(profiles)
    if not l2_models:
        l2_models = tuple(profiles)

    if "env" in profiles:
        l1_models = ("env",) + tuple(name for name in l1_models if name != "env")
        l2_models = ("env",) + tuple(name for name in l2_models if name != "env")

    return LLMConfig(
        profiles=profiles,
        l1_models=l1_models,
        l2_models=l2_models,
        vlm_models=vlm_models,
        default_timeout=default_timeout,
    )


def load_digestion_config(
    user_cfg: Mapping[str, Any] | None = None,
) -> DigestionConfig:
    """Read the optional ``digestion`` object, clamping values sensibly."""
    base_cfg: Mapping[str, Any] = user_cfg if isinstance(user_cfg, Mapping) else {}
    raw = base_cfg.get("digestion")
    if not isinstance(raw, Mapping):
        raw = {}
    l2_hour = _as_int(raw.get("l2_hour"), 23, minimum=0)
    l2_minute = _as_int(raw.get("l2_minute"), 30, minimum=0)
    if l2_hour > 23:
        l2_hour = 23
    if l2_minute > 59:
        l2_minute = 30
    return DigestionConfig(
        settle_minutes=_as_int(raw.get("settle_minutes"), 10, minimum=0),
        max_chunk_minutes=_as_int(raw.get("max_chunk_minutes"), 90, minimum=1),
        max_token_budget=_as_int(raw.get("max_token_budget"), 3500, minimum=1),
        l1_interval_sec=_as_int(raw.get("l1_interval_sec"), 3600, minimum=1),
        l2_hour=l2_hour,
        l2_minute=l2_minute,
        raw_retention_days=_as_int(raw.get("raw_retention_days"), 3, minimum=0),
    )


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off", ""}:
            return False
    return default


def _as_optional_path(value: Any) -> Path | None:
    text = _as_str(value)
    if not text:
        return None
    return Path(os.path.expandvars(text)).expanduser()


def load_daily_report_config(
    user_cfg: Mapping[str, Any] | None = None,
) -> DailyReportConfig:
    """Read the optional ``daily_report`` setting from ``config.json``.

    Accepts either a boolean shorthand (``"daily_report": true``) or an object
    ``{"enabled": true, "output_dir": "...", "template_path": "..."}``.
    Disabled by default so nothing is written unless the user opts in.
    """
    base_cfg: Mapping[str, Any] = user_cfg if isinstance(user_cfg, Mapping) else {}
    raw = base_cfg.get("daily_report")
    if isinstance(raw, bool):
        return DailyReportConfig(enabled=raw)
    if not isinstance(raw, Mapping):
        return DailyReportConfig(enabled=False)
    return DailyReportConfig(
        enabled=_as_bool(raw.get("enabled"), default=False),
        output_dir=_as_optional_path(raw.get("output_dir")),
        template_path=_as_optional_path(raw.get("template_path")),
        auto_open=_as_bool(raw.get("auto_open"), default=False),
    )


def load_context_config(
    user_cfg: Mapping[str, Any] | None = None,
) -> ContextConfig:
    """Read optional ``context`` hints (``user_context``, ``test_hosts``).

    Accepts either a nested ``{"context": {"user_context": ..., "test_hosts": [...]}}``
    object or top-level ``user_context`` / ``test_hosts`` keys in ``config.json``.
    """
    base_cfg: Mapping[str, Any] = user_cfg if isinstance(user_cfg, Mapping) else {}
    raw = base_cfg.get("context")
    section: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    user_context = _as_str(section.get("user_context")) or _as_str(
        base_cfg.get("user_context")
    )
    test_hosts = _as_name_tuple(section.get("test_hosts")) or _as_name_tuple(
        base_cfg.get("test_hosts")
    )
    return ContextConfig(user_context=user_context, test_hosts=test_hosts)


@dataclass(slots=True)
class VisualCaptureSettings:
    """Python-side view of ``visual_capture`` in ``config.json``."""

    enabled: bool = True
    mode: str = "ax_ocr"  # "ax_ocr" | "vlm" | "hybrid"
    vlm_max_frames_per_chunk: int = 4
    vlm_delete_after_digest: bool = True

    @property
    def uses_vlm(self) -> bool:
        return self.enabled and self.mode in ("vlm", "hybrid")


def load_visual_capture_config(
    user_cfg: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> VisualCaptureSettings:
    """Read ``visual_capture`` mode and VLM consumption settings."""
    env = os.environ if env is None else env
    base_cfg: Mapping[str, Any] = user_cfg if isinstance(user_cfg, Mapping) else {}
    raw = base_cfg.get("visual_capture")
    section: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}

    enabled = _as_bool(section.get("enabled"), default=True)
    if (env.get("MEMEX_VISUAL_CAPTURE") or "").strip():
        enabled = _as_bool(env.get("MEMEX_VISUAL_CAPTURE"), default=enabled)

    raw_mode = _as_str(env.get("MEMEX_VISUAL_MODE")) or _as_str(section.get("mode"))
    lowered = raw_mode.lower()
    if lowered in ("vlm", "vision", "dayflow"):
        mode = "vlm"
    elif lowered in ("hybrid", "both"):
        mode = "hybrid"
    else:
        mode = "ax_ocr"

    return VisualCaptureSettings(
        enabled=enabled,
        mode=mode,
        vlm_max_frames_per_chunk=_as_int(
            section.get("vlm_max_frames_per_chunk"), 4, minimum=1
        ),
        vlm_delete_after_digest=_as_bool(
            section.get("vlm_delete_after_digest"), default=True
        ),
    )
