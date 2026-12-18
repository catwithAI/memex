from pathlib import Path

from memex.config import (
    DEFAULT_HTTP_PORT,
    Config,
    ContextConfig,
    load_config,
    load_context_config,
    resolve_data_dir,
    resolve_http_port,
)


def test_defaults_point_at_home_dot_memex() -> None:
    assert resolve_data_dir({}) == Path.home() / ".memex"
    assert resolve_http_port({}) == DEFAULT_HTTP_PORT


def test_env_overrides(tmp_path: Path) -> None:
    env = {"MEMEX_DATA_DIR": str(tmp_path / "custom"), "MEMEX_HTTP_PORT": "42000"}
    config = load_config(env)
    assert config.data_dir == tmp_path / "custom"
    assert config.http_port == 42000
    assert config.raw_db_path == tmp_path / "custom" / "raw.db"
    assert config.memory_db_path == tmp_path / "custom" / "memory.db"
    assert config.socket_path == tmp_path / "custom" / "memex.sock"
    assert config.media_dir == tmp_path / "custom" / "media"


def test_tilde_and_bad_port(monkeypatch) -> None:
    monkeypatch.setenv("HOME", "/tmp/fake-home")
    config = Config.from_env({"MEMEX_DATA_DIR": "~/memex-test", "MEMEX_HTTP_PORT": "nope"})
    assert config.data_dir == Path("/tmp/fake-home/memex-test")
    assert config.http_port == DEFAULT_HTTP_PORT


def test_out_of_range_port_is_ignored() -> None:
    assert resolve_http_port({"MEMEX_HTTP_PORT": "99999"}) == DEFAULT_HTTP_PORT
    assert resolve_http_port({"MEMEX_HTTP_PORT": "0"}) == DEFAULT_HTTP_PORT


def test_ensure_data_dir(tmp_path: Path) -> None:
    config = Config(data_dir=tmp_path / "data")
    config.ensure_data_dir()
    assert config.data_dir.is_dir()
    assert config.media_dir.is_dir()


def test_load_context_config() -> None:
    empty = load_context_config({})
    assert empty == ContextConfig()
    assert empty.is_empty
    assert empty.format_prompt_block() == ""
    assert empty.to_prompt_dict() == {}

    nested = load_context_config(
        {
            "context": {
                "user_context": "  Blade Agent & model eval engineering  ",
                "test_hosts": ["192.168.130.8", "192.168.130.8", "localhost:8000"],
            }
        }
    )
    assert nested.user_context == "Blade Agent & model eval engineering"
    assert nested.test_hosts == ("192.168.130.8", "localhost:8000")
    assert not nested.is_empty
    assert "192.168.130.8" in nested.format_prompt_block()
    assert nested.to_prompt_dict() == {
        "user_context": "Blade Agent & model eval engineering",
        "test_hosts": ["192.168.130.8", "localhost:8000"],
    }

    top_level = load_context_config(
        {"user_context": "Platform dev", "test_hosts": "192.168.130.8"}
    )
    assert top_level.user_context == "Platform dev"
    assert top_level.test_hosts == ("192.168.130.8",)
