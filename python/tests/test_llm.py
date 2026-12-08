from __future__ import annotations

import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from memex.config import (
    Config,
    DigestionConfig,
    LLMConfig,
    LLMProfile,
    load_digestion_config,
    load_llm_config,
    load_user_config,
)
from memex.llm import (
    LLMResponse,
    LLMRouterError,
    LLMUsage,
    ModelRouter,
    _chat_completions_url,
    parse_json_content,
)


# --------------------------------------------------------------------- helpers
def make_profile(
    name: str,
    *,
    api_key: str = "test-key",
    model: str = "test-model",
    base_url: str = "https://api.example.com/v1",
    max_retries: int = 0,
) -> LLMProfile:
    return LLMProfile(
        name=name,
        base_url=base_url,
        model=model,
        api_key=api_key,
        max_retries=max_retries,
    )


def completion_body(content: str, usage: dict[str, int] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "choices": [{"message": {"content": content}}],
    }
    if usage is not None:
        body["usage"] = usage
    return body


# ----------------------------------------------------------------------- URLs
def test_chat_completions_url_variants() -> None:
    assert (
        _chat_completions_url("https://api.example.com")
        == "https://api.example.com/v1/chat/completions"
    )
    assert (
        _chat_completions_url("https://api.example.com/v1")
        == "https://api.example.com/v1/chat/completions"
    )
    assert (
        _chat_completions_url("https://api.example.com/v1/chat/completions")
        == "https://api.example.com/v1/chat/completions"
    )
    assert (
        _chat_completions_url("https://api.example.com/v1/")
        == "https://api.example.com/v1/chat/completions"
    )


# --------------------------------------------------------------- JSON parsing
def test_parse_json_content_plain_fenced_and_prose() -> None:
    assert parse_json_content('{"title": "hello"}') == {"title": "hello"}
    assert parse_json_content('```json\n{"title": "hello"}\n```') == {
        "title": "hello"
    }
    assert parse_json_content('Here is the result:\n{"a": 1, "b": {"c": 2}}\nDone.') == {
        "a": 1,
        "b": {"c": 2},
    }
    # Braces inside JSON strings must not confuse the balanced scanner.
    assert parse_json_content('prose {"text": "a } b", "n": 1} tail') == {
        "text": "a } b",
        "n": 1,
    }


def test_parse_json_content_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        parse_json_content("no json here")
    with pytest.raises(ValueError):
        parse_json_content("")


# ----------------------------------------------------------------- user config
def test_config_path_property(tmp_path: Path) -> None:
    assert Config(data_dir=tmp_path).config_path == tmp_path / "config.json"


def test_load_user_config_missing_and_invalid(tmp_path: Path) -> None:
    assert load_user_config(tmp_path / "missing.json") == {}

    broken = tmp_path / "broken.json"
    broken.write_text("{not valid json", encoding="utf-8")
    assert load_user_config(broken) == {}

    not_object = tmp_path / "list.json"
    not_object.write_text("[1, 2, 3]", encoding="utf-8")
    assert load_user_config(not_object) == {}


def test_load_user_config_reads_object(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"llm": {"profiles": {}}}), encoding="utf-8")
    assert load_user_config(path) == {"llm": {"profiles": {}}}


# ---------------------------------------------------------------- LLM config
def test_load_llm_config_from_user_file() -> None:
    config = load_llm_config(
        {
            "llm": {
                "profiles": {
                    "primary": {
                        "base_url": "https://a.example.com/v1",
                        "model": "big-model",
                        "api_key_env": "PRIMARY_KEY",
                        "timeout": 12.5,
                        "max_retries": 1,
                        "extra_headers": {"X-Org": "acme"},
                    },
                    "backup": {
                        "base_url": "https://b.example.com",
                        "model": "small-model",
                        "api_key": "inline-key",
                    },
                },
                "l1_models": ["primary", "backup"],
                "l2_models": ["primary"],
                "default_timeout": 45,
            }
        },
        {},
    )
    assert config.default_timeout == 45
    assert config.l1_models == ("primary", "backup")
    assert config.l2_models == ("primary",)
    primary = config.profiles["primary"]
    assert primary.timeout == 12.5
    assert primary.max_retries == 1
    assert primary.extra_headers == {"X-Org": "acme"}
    assert primary.resolve_api_key({}) == ""
    assert primary.resolve_api_key({"PRIMARY_KEY": "secret"}) == "secret"
    assert config.profiles["backup"].resolve_api_key({}) == "inline-key"


def test_load_llm_config_env_override_prepends_env_profile() -> None:
    config = load_llm_config(
        {
            "llm": {
                "profiles": {
                    "saved": {
                        "base_url": "https://saved.example.com",
                        "model": "saved-model",
                        "api_key": "saved-key",
                    }
                },
                "l1_models": ["saved"],
                "l2_models": ["saved"],
            }
        },
        {
            "MEMEX_LLM_API_KEY": "env-key",
            "MEMEX_LLM_BASE_URL": "https://env.example.com/v1",
            "MEMEX_LLM_MODEL": "env-model",
        },
    )
    assert config.l1_models == ("env", "saved")
    assert config.l2_models == ("env", "saved")
    env_profile = config.profiles["env"]
    assert env_profile.resolve_api_key({}) == "env-key"
    assert env_profile.base_url == "https://env.example.com/v1"
    assert env_profile.model == "env-model"


def test_load_llm_config_env_partial_merges_with_existing_env_profile() -> None:
    config = load_llm_config(
        {
            "llm": {
                "profiles": {
                    "env": {
                        "base_url": "https://saved-env.example.com",
                        "model": "saved-env-model",
                    }
                },
                "l1_models": ["env"],
                "l2_models": ["env"],
            }
        },
        {"MEMEX_LLM_API_KEY": "only-key"},
    )
    profile = config.profiles["env"]
    assert profile.base_url == "https://saved-env.example.com"
    assert profile.model == "saved-env-model"
    assert profile.resolve_api_key({}) == "only-key"


def test_load_llm_config_env_only_and_defaults() -> None:
    config = load_llm_config(
        {},
        {
            "MEMEX_LLM_API_KEY": "k",
            "MEMEX_LLM_BASE_URL": "https://x.example.com",
            "MEMEX_LLM_MODEL": "m",
        },
    )
    assert list(config.profiles) == ["env"]
    assert config.l1_models == ("env",)
    assert config.l2_models == ("env",)
    assert config.default_timeout == 60.0


def test_load_llm_config_empty() -> None:
    config = load_llm_config(None, {})
    assert isinstance(config, LLMConfig)
    assert config.profiles == {}
    assert config.l1_models == ()
    assert config.l2_models == ()


def test_load_digestion_config_defaults_and_overrides() -> None:
    assert load_digestion_config({}) == DigestionConfig()
    config = load_digestion_config(
        {
            "digestion": {
                "settle_minutes": 5,
                "max_chunk_minutes": 120,
                "max_token_budget": 8000,
                "l1_interval_sec": 600,
                "l2_hour": 22,
                "l2_minute": 15,
            }
        }
    )
    assert config == DigestionConfig(
        settle_minutes=5,
        max_chunk_minutes=120,
        max_token_budget=8000,
        l1_interval_sec=600,
        l2_hour=22,
        l2_minute=15,
    )


def test_load_digestion_config_clamps_and_ignores_bad_values() -> None:
    config = load_digestion_config(
        {
            "digestion": {
                "settle_minutes": -1,
                "max_chunk_minutes": 0,
                "max_token_budget": "nope",
                "l2_hour": 99,
                "l2_minute": 99,
            }
        }
    )
    assert config.settle_minutes == 10
    assert config.max_chunk_minutes == 90
    assert config.max_token_budget == 3500
    assert config.l2_hour == 23
    assert config.l2_minute == 30


# --------------------------------------------------------------------- router
def test_available_profiles_filters_and_orders() -> None:
    config = LLMConfig(
        profiles={
            "good": make_profile("good"),
            "no-key": make_profile("no-key", api_key=""),
            "no-model": make_profile("no-model", model=""),
            "other": make_profile("other"),
        },
        l1_models=("no-key", "good", "no-model", "other", "good"),
        l2_models=("other",),
    )
    router = ModelRouter(config, env={})
    assert [p.name for p in router.available_profiles("l1")] == ["good", "other"]
    assert [p.name for p in router.available_profiles("l2")] == ["other"]


def test_available_profiles_resolves_api_key_env() -> None:
    profile = LLMProfile(
        name="p",
        base_url="https://x",
        model="m",
        api_key_env="MY_KEY",
    )
    router = ModelRouter(
        LLMConfig(profiles={"p": profile}, l1_models=("p",), l2_models=("p",)),
        env={"MY_KEY": "resolved"},
    )
    assert [p.name for p in router.available_profiles("l1")] == ["p"]


def test_complete_json_success_and_request_shape() -> None:
    calls: list[dict[str, Any]] = []

    def transport(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float):
        calls.append(
            {"url": url, "payload": payload, "headers": dict(headers), "timeout": timeout}
        )
        return 200, completion_body(
            '```json\n{"answer": 42, "items": ["a", "b"]}\n```',
            usage={"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        )

    profile = make_profile("primary")
    config = LLMConfig(
        profiles={"primary": profile},
        l1_models=("primary",),
        l2_models=("primary",),
    )
    router = ModelRouter(config, env={}, transport=transport)
    response = router.complete_json("l1", "system", "user")

    assert isinstance(response, LLMResponse)
    assert response.parsed_json == {"answer": 42, "items": ["a", "b"]}
    assert response.profile_name == "primary"
    assert response.model == "test-model"
    assert response.usage == LLMUsage(
        prompt_tokens=11, completion_tokens=7, total_tokens=18
    )
    assert response.latency_ms >= 0

    assert len(calls) == 1
    call = calls[0]
    assert call["url"] == "https://api.example.com/v1/chat/completions"
    assert call["headers"]["Authorization"] == "Bearer test-key"
    assert call["headers"]["Content-Type"] == "application/json"
    assert call["payload"]["model"] == "test-model"
    assert call["payload"]["temperature"] == 0.0
    assert call["payload"]["response_format"] == {"type": "json_object"}
    assert call["payload"]["messages"] == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "user"},
    ]


def test_complete_json_falls_back_to_next_profile() -> None:
    calls: list[str] = []

    def transport(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float):
        calls.append(payload["model"])
        if payload["model"] == "bad-model":
            return 500, "server exploded"
        return 200, completion_body('{"ok": true}')

    config = LLMConfig(
        profiles={
            "bad": make_profile("bad", model="bad-model"),
            "good": make_profile("good", model="good-model"),
        },
        l1_models=("bad", "good"),
        l2_models=("bad", "good"),
    )
    router = ModelRouter(config, env={}, transport=transport)
    response = router.complete_json("l2", "s", "u")
    assert response.parsed_json == {"ok": True}
    assert response.profile_name == "good"
    assert calls == ["bad-model", "good-model"]


def test_complete_json_retries_without_response_format_on_400() -> None:
    payloads: list[dict[str, Any]] = []

    def transport(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float):
        payloads.append(dict(payload))
        if "response_format" in payload:
            return 400, "response_format unsupported"
        return 200, completion_body('{"ok": 1}')

    config = LLMConfig(
        profiles={"p": make_profile("p")},
        l1_models=("p",),
        l2_models=("p",),
    )
    router = ModelRouter(config, env={}, transport=transport)
    response = router.complete_json("l1", "s", "u")
    assert response.parsed_json == {"ok": 1}
    assert len(payloads) == 2
    assert "response_format" in payloads[0]
    assert "response_format" not in payloads[1]


def test_complete_json_retries_without_response_format_on_http_error() -> None:
    calls = 0

    def transport(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float):
        nonlocal calls
        calls += 1
        if "response_format" in payload:
            raise urllib.error.HTTPError(url, 400, "bad request", None, None)
        return 200, completion_body('{"ok": true}')

    config = LLMConfig(
        profiles={"p": make_profile("p")},
        l1_models=("p",),
        l2_models=("p",),
    )
    router = ModelRouter(config, env={}, transport=transport)
    assert router.complete_json("l1", "s", "u").parsed_json == {"ok": True}
    assert calls == 2


def test_complete_json_retries_transient_network_error() -> None:
    calls = 0

    def transport(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.URLError("temporarily down")
        return 200, completion_body('{"ok": true}')

    config = LLMConfig(
        profiles={"p": make_profile("p", max_retries=1)},
        l1_models=("p",),
        l2_models=("p",),
    )
    router = ModelRouter(config, env={}, transport=transport)
    response = router.complete_json("l1", "s", "u")
    assert response.parsed_json == {"ok": True}
    assert calls == 2


def test_complete_json_raises_with_all_errors() -> None:
    def transport(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float):
        return 503, "unavailable"

    config = LLMConfig(
        profiles={"a": make_profile("a"), "b": make_profile("b")},
        l1_models=("a", "b"),
        l2_models=("a", "b"),
    )
    router = ModelRouter(config, env={}, transport=transport)
    with pytest.raises(LLMRouterError) as excinfo:
        router.complete_json("l1", "s", "u")
    assert len(excinfo.value.errors) == 2
    assert excinfo.value.errors[0].startswith("a:")
    assert excinfo.value.errors[1].startswith("b:")


def test_complete_json_raises_when_nothing_configured() -> None:
    router = ModelRouter(LLMConfig(), env={}, transport=lambda *a: None)
    with pytest.raises(LLMRouterError):
        router.complete_json("l1", "s", "u")


def test_complete_json_profile_override() -> None:
    def transport(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float):
        return 200, completion_body('{"picked": "override"}')

    config = LLMConfig(
        profiles={
            "only-l2": make_profile("only-l2"),
            "override": make_profile("override"),
        },
        l1_models=(),
        l2_models=("only-l2",),
    )
    router = ModelRouter(config, env={}, transport=transport)
    response = router.complete_json("l1", "s", "u", profile_override="override")
    assert response.profile_name == "override"
    with pytest.raises(LLMRouterError):
        router.complete_json("l1", "s", "u", profile_override="missing")


def test_transport_accepts_single_payload_argument() -> None:
    seen: list[Any] = []

    def transport(payload: dict[str, Any]):
        seen.append(payload)
        return completion_body('{"ok": true}')

    config = LLMConfig(
        profiles={"p": make_profile("p")},
        l1_models=("p",),
        l2_models=("p",),
    )
    router = ModelRouter(config, env={}, transport=transport)
    response = router.complete_json("l1", "s", "u")
    assert response.parsed_json == {"ok": True}
    assert seen and seen[0]["model"] == "test-model"