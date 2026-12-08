"""Unit tests for the privacy redaction gateway."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from memex.privacy import (
    DEFAULT_EXCLUDED_APPS,
    DEFAULT_EXCLUDED_BUNDLE_IDS,
    PrivacyConfig,
    PrivacyFilter,
)

# Build fake credentials at runtime so no real-looking token is committed.
OPENAI_KEY = "sk-" + "a" * 24
ANTHROPIC_KEY = "sk-ant-" + "b" * 24
STRIPE_KEY = "sk_live_" + "4" * 24
GITHUB_TOKEN = "ghp_" + "A1" * 12
GITHUB_PAT = "github_pat_" + "B2" * 12
AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"
GOOGLE_KEY = "AIza" + "g" * 35
SLACK_TOKEN = "xoxb-" + "a" * 24
BEARER_TOKEN = "bearer-" + "c" * 24
JWT_TOKEN = "eyJ" + "a" * 16 + "." + "b" * 16 + "." + "c" * 16
PEM_HEADER = "-" * 5 + "BEGIN RSA PRIVATE KEY" + "-" * 5
PEM_FOOTER = "-" * 5 + "END RSA PRIVATE KEY" + "-" * 5
PEM_KEY = PEM_HEADER + "\n" + "MIIE" + "x" * 40 + "\n" + PEM_FOOTER


# ------------------------------------------------------------------- config
def test_default_config_contains_sensitive_apps() -> None:
    config = PrivacyConfig()
    assert config.excluded_apps == DEFAULT_EXCLUDED_APPS
    assert config.excluded_bundle_ids == DEFAULT_EXCLUDED_BUNDLE_IDS
    assert "loginwindow" in config.excluded_apps
    assert "1Password" in config.excluded_apps
    assert "Keychain Access" in config.excluded_apps
    assert config.excluded_domains == ()
    assert config.excluded_keywords == ()
    assert config.redact_secrets is True
    assert config.redact_pii is False


def test_config_is_frozen() -> None:
    config = PrivacyConfig()
    with pytest.raises(FrozenInstanceError):
        config.redact_pii = True  # type: ignore[misc]


def test_config_from_dict_merges_defaults() -> None:
    config = PrivacyConfig.from_dict(
        {
            "excluded_apps": ["MySecretApp", "1password"],
            "excluded_bundle_ids": ["com.example.secret"],
            "excluded_domains": ["private.example"],
            "excluded_keywords": ["confidential"],
            "redact_pii": True,
        }
    )
    assert "MySecretApp" in config.excluded_apps
    assert "loginwindow" in config.excluded_apps
    # Case-insensitive de-duplication keeps only one variant.
    assert sum(1 for app in config.excluded_apps if app.casefold() == "1password") == 1
    assert "com.example.secret" in config.excluded_bundle_ids
    assert "com.apple.loginwindow" in config.excluded_bundle_ids
    assert config.excluded_domains == ("private.example",)
    assert config.excluded_keywords == ("confidential",)
    assert config.redact_pii is True


def test_config_from_dict_can_replace_defaults() -> None:
    config = PrivacyConfig.from_dict(
        {
            "replace_defaults": True,
            "excluded_apps": ["OnlyApp"],
            "excluded_bundle_ids": ["com.only.app"],
        }
    )
    assert config.excluded_apps == ("OnlyApp",)
    assert config.excluded_bundle_ids == ("com.only.app",)
    assert "loginwindow" not in config.excluded_apps


def test_config_from_dict_accepts_aliases_and_none() -> None:
    assert PrivacyConfig.from_dict(None) == PrivacyConfig()
    config = PrivacyConfig.from_dict(
        {
            "exclude_domains": "bank.example",
            "exclude_keywords": "salary",
            "redact_secrets": False,
        }
    )
    assert config.excluded_domains == ("bank.example",)
    assert config.excluded_keywords == ("salary",)
    assert config.redact_secrets is False


# ---------------------------------------------------------------- exclusion
def test_excludes_app_case_insensitively() -> None:
    privacy = PrivacyFilter()
    excluded, reason = privacy.should_exclude_event({"app": "LoginWindow"})
    assert excluded is True
    assert reason.startswith("excluded_app")


def test_excludes_app_name_from_payload() -> None:
    privacy = PrivacyFilter()
    excluded, _ = privacy.should_exclude_event(
        {"app": "com.example.helper", "payload": {"app_name": "SecurityAgent"}}
    )
    assert excluded is True


def test_excludes_bundle_id_from_payload_and_app_field() -> None:
    privacy = PrivacyFilter()
    excluded, reason = privacy.should_exclude_event(
        {"app": "Something", "payload": {"bundle_id": "com.1password.1password"}}
    )
    assert excluded is True
    assert reason.startswith("excluded_bundle_id")

    by_app_field, _ = privacy.should_exclude_event(
        {"app": "com.apple.loginwindow"}
    )
    assert by_app_field is True


def test_excludes_domains_from_payload_url_and_context() -> None:
    privacy = PrivacyFilter(
        PrivacyConfig.from_dict(
            {"replace_defaults": True, "excluded_domains": ("secret.example",)}
        )
    )
    assert privacy.should_exclude_event(
        {"app": "Chrome", "payload": {"domain": "mail.secret.example"}}
    )[0]
    assert privacy.should_exclude_event(
        {"app": "Chrome", "payload": {"url": "https://secret.example/path"}}
    )[0]
    assert privacy.should_exclude_event(
        {"app": "Chrome", "context_key": "secret.example"}
    )[0]
    # Suffix must fall on a label boundary, not an arbitrary string tail.
    assert not privacy.should_exclude_event(
        {"app": "Chrome", "payload": {"domain": "notsecret.example"}}
    )[0]
    assert not privacy.should_exclude_event(
        {"app": "Chrome", "payload": {"domain": "example.com"}}
    )[0]


def test_excludes_keywords_case_insensitively_across_fields() -> None:
    privacy = PrivacyFilter(
        PrivacyConfig.from_dict(
            {"replace_defaults": True, "excluded_keywords": ("confidential",)}
        )
    )
    assert privacy.should_exclude_event(
        {"app": "Editor", "text_content": "This is CONFIDENTIAL material"}
    )[0]
    assert privacy.should_exclude_event(
        {"app": "Chrome", "payload": {"title": "Confidential roadmap"}}
    )[0]
    assert privacy.should_exclude_event(
        {"app": "zsh", "payload": {"command": "cat confidential.txt"}}
    )[0]
    assert not privacy.should_exclude_event(
        {"app": "Editor", "text_content": "public material"}
    )[0]


def test_excludes_spans_by_app_or_bundle() -> None:
    privacy = PrivacyFilter()
    assert privacy.should_exclude_span(
        {"app": "com.1password.1password", "app_name": "1Password"}
    )
    assert privacy.should_exclude_span({"app": "com.apple.loginwindow"})
    assert not privacy.should_exclude_span(
        {"app": "com.googlecode.iterm2", "app_name": "iTerm2"}
    )


def test_clean_event_is_not_excluded_and_has_no_reason() -> None:
    privacy = PrivacyFilter()
    excluded, reason = privacy.should_exclude_event(
        {
            "app": "com.google.Chrome",
            "context_key": "github.com",
            "text_content": "memex repository",
            "payload": {"url": "https://github.com/acme/memex", "title": "memex"},
        }
    )
    assert excluded is False
    assert reason == ""


# ---------------------------------------------------------------- redaction
@pytest.mark.parametrize(
    ("secret", "marker"),
    [
        (PEM_KEY, "[REDACTED:PRIVATE_KEY]"),
        (OPENAI_KEY, "[REDACTED:API_KEY]"),
        (ANTHROPIC_KEY, "[REDACTED:API_KEY]"),
        (STRIPE_KEY, "[REDACTED:API_KEY]"),
        (GITHUB_TOKEN, "[REDACTED:GITHUB_TOKEN]"),
        (GITHUB_PAT, "[REDACTED:GITHUB_TOKEN]"),
        (AWS_KEY, "[REDACTED:AWS_KEY]"),
        (GOOGLE_KEY, "[REDACTED:GOOGLE_KEY]"),
        (SLACK_TOKEN, "[REDACTED:SLACK_TOKEN]"),
        (f"Bearer {BEARER_TOKEN}", "[REDACTED:TOKEN]"),
        (JWT_TOKEN, "[REDACTED:TOKEN]"),
    ],
)
def test_redacts_known_secret_formats(secret: str, marker: str) -> None:
    privacy = PrivacyFilter()
    redacted, count = privacy.redact_text(f"before {secret} after")
    assert count == 1
    assert marker in redacted
    assert secret not in redacted
    assert redacted.startswith("before ")
    assert redacted.endswith(" after")


def test_redacts_multiple_secrets_and_counts_them() -> None:
    privacy = PrivacyFilter()
    text = f"{OPENAI_KEY} / {AWS_KEY} / {GITHUB_TOKEN}"
    redacted, count = privacy.redact_text(text)
    assert count == 3
    assert "[REDACTED:API_KEY]" in redacted
    assert "[REDACTED:AWS_KEY]" in redacted
    assert "[REDACTED:GITHUB_TOKEN]" in redacted


def test_redacts_url_query_secrets_preserving_keys() -> None:
    privacy = PrivacyFilter()
    token_value = "topsecret" + "value"
    api_value = "another" + "secret"
    text = (
        "https://api.example/cb?token="
        + token_value
        + "&api_key="
        + api_value
        + "&page=2"
    )
    redacted, count = privacy.redact_text(text)
    assert count == 2
    assert "token=[REDACTED:SECRET]" in redacted
    assert "api_key=[REDACTED:SECRET]" in redacted
    assert token_value not in redacted
    assert api_value not in redacted
    assert "page=2" in redacted


def test_redacts_env_assignments_preserving_keys() -> None:
    privacy = PrivacyFilter()
    password = "hunter" + "2"
    passphrase = "two" + " words"
    secret = "abc" + "123"
    text = (
        "OPENAI_API_KEY="
        + password
        + " PASSWORD='"
        + passphrase
        + "' SECRET="
        + secret
    )
    redacted, count = privacy.redact_text(text)
    assert count == 3
    assert "OPENAI_API_KEY=[REDACTED:SECRET]" in redacted
    assert "PASSWORD=[REDACTED:SECRET]" in redacted
    assert "SECRET=[REDACTED:SECRET]" in redacted
    assert password not in redacted
    assert secret not in redacted


def test_redacts_cli_secret_flags_preserving_flags() -> None:
    privacy = PrivacyFilter()
    token_value = "abc" + "123"
    api_value = "xyz" + "789"
    passphrase = "hunter" + "2"
    text = (
        "tool --token "
        + token_value
        + " --api-key="
        + api_value
        + " --password "
        + passphrase
    )
    redacted, count = privacy.redact_text(text)
    assert count == 3
    assert "--token [REDACTED:SECRET]" in redacted
    assert "--api-key=[REDACTED:SECRET]" in redacted
    assert passphrase not in redacted
    assert token_value not in redacted
    assert api_value not in redacted


def test_pii_is_only_redacted_when_enabled() -> None:
    phone = "138" + "1234" + "5678"
    text = f"mail alice@example.com or call {phone}"
    disabled = PrivacyFilter()
    unchanged, count = disabled.redact_text(text)
    assert count == 0
    assert unchanged == text

    enabled = PrivacyFilter(PrivacyConfig(redact_pii=True))
    redacted, count = enabled.redact_text(text)
    assert count == 2
    assert "alice@example.com" not in redacted
    assert phone not in redacted
    assert redacted.count("[REDACTED:PII]") == 2


def test_redact_secrets_can_be_disabled() -> None:
    privacy = PrivacyFilter(PrivacyConfig(redact_secrets=False))
    text = f"key {OPENAI_KEY}"
    redacted, count = privacy.redact_text(text)
    assert count == 0
    assert redacted == text


def test_redact_text_handles_empty_and_non_string() -> None:
    privacy = PrivacyFilter()
    assert privacy.redact_text("") == ("", 0)
    assert privacy.redact_text(None) == ("", 0)  # type: ignore[arg-type]
    text, count = privacy.redact_text(12345)  # type: ignore[arg-type]
    assert text == "12345"
    assert count == 0


# --------------------------------------------------------------- sanitizing
def test_sanitize_event_returns_none_for_excluded_event() -> None:
    privacy = PrivacyFilter()
    sanitized, stats = privacy.sanitize_event(
        {"id": 1, "app": "loginwindow", "text_content": "password field"}
    )
    assert sanitized is None
    assert stats == {"redactions": 0}


def test_sanitize_event_redacts_text_and_payload_without_mutation() -> None:
    privacy = PrivacyFilter()
    original = {
        "id": 7,
        "ts": 123,
        "source": "terminal",
        "app": "zsh",
        "text_content": f"export OPENAI_API_KEY={OPENAI_KEY}",
        "payload": {
            "command": f"curl -H 'Authorization: Bearer {BEARER_TOKEN}'",
            "url": f"https://x.example/?token={SLACK_TOKEN}",
            "title": "clean",
            "exit_code": 0,
        },
    }
    snapshot = {
        "text_content": original["text_content"],
        "payload": dict(original["payload"]),
    }

    sanitized, stats = privacy.sanitize_event(original)

    assert sanitized is not None
    assert stats["redactions"] >= 3
    assert OPENAI_KEY not in sanitized["text_content"]
    assert BEARER_TOKEN not in sanitized["payload"]["command"]
    assert SLACK_TOKEN not in sanitized["payload"]["url"]
    assert "[REDACTED:" in sanitized["payload"]["url"]
    assert sanitized["payload"]["title"] == "clean"
    assert sanitized["payload"]["exit_code"] == 0

    # Original mapping is untouched.
    assert original["text_content"] == snapshot["text_content"]
    assert original["payload"] == snapshot["payload"]
    assert sanitized is not original
    assert sanitized["payload"] is not original["payload"]


def test_sanitize_event_redacts_nested_payload_values() -> None:
    privacy = PrivacyFilter()
    sanitized, stats = privacy.sanitize_event(
        {
            "app": "app",
            "payload": {
                "headers": {"Authorization": f"Bearer {BEARER_TOKEN}"},
                "secrets": [OPENAI_KEY, "plain"],
            },
        }
    )
    assert sanitized is not None
    assert stats["redactions"] == 2
    assert BEARER_TOKEN not in sanitized["payload"]["headers"]["Authorization"]
    assert OPENAI_KEY not in sanitized["payload"]["secrets"][0]
    assert sanitized["payload"]["secrets"][1] == "plain"


def test_sanitize_clean_event_reports_zero_redactions() -> None:
    privacy = PrivacyFilter()
    original = {
        "id": 1,
        "ts": 1,
        "source": "browser",
        "app": "Chrome",
        "text_content": "a normal page",
        "payload": {"url": "https://example.com", "title": "Example"},
    }
    sanitized, stats = privacy.sanitize_event(original)
    assert sanitized is not None
    assert stats == {"redactions": 0}
    assert sanitized["text_content"] == "a normal page"
    assert sanitized["payload"] == original["payload"]