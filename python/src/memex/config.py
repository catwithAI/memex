"""Configuration and runtime path resolution for Memex.

Everything lives under ``MEMEX_DATA_DIR`` (default ``~/.memex``).  The daemon
owns ``raw.db``; the Python side owns ``memory.db``.  Both the Unix socket and
the HTTP port belong to the daemon but are resolved here so that CLI/MCP users
can display or connect to them consistently.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

DEFAULT_HTTP_PORT = 41937
DEFAULT_DATA_DIRNAME = ".memex"

ENV_DATA_DIR = "MEMEX_DATA_DIR"
ENV_HTTP_PORT = "MEMEX_HTTP_PORT"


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

    def ensure_data_dir(self) -> Path:
        """Create the data directory (and media dir) if missing."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        return self.data_dir


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Convenience wrapper around :meth:`Config.from_env`."""
    return Config.from_env(env)