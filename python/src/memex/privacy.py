"""Privacy redaction gateway for the Memex digestion pipeline.

Every raw event/span passes through :class:`PrivacyFilter` before it reaches a
summarizer or an LLM prompt.  The filter has two jobs:

* **Exclusion** — drop activity from sensitive applications (password managers,
  authentication dialogs, ...), user-configured domains, or events whose text
  contains a forbidden keyword.
* **Redaction** — replace credentials, tokens and (optionally) PII in free text
  and event payloads with stable ``[REDACTED:...]`` markers.

The module is deliberately dependency-free and deterministic so it can be used
from the worker, the CLI, or an MCP server without extra configuration.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

__all__ = ["PrivacyConfig", "PrivacyFilter", "DEFAULT_EXCLUDED_APPS", "DEFAULT_EXCLUDED_BUNDLE_IDS"]


DEFAULT_EXCLUDED_APPS: tuple[str, ...] = (
    "loginwindow",
    "SecurityAgent",
    "SecurityAgentHelper",
    "UserNotificationCenter",
    "NotificationCenter",
    "Lark Helper",
    "Dock",
    "ControlCenter",
    "WindowServer",
    "Spotlight",
    "1Password",
    "1Password 7",
    "Bitwarden",
    "KeePassXC",
    "Keychain Access",
)

DEFAULT_EXCLUDED_BUNDLE_IDS: tuple[str, ...] = (
    "com.apple.loginwindow",
    "com.apple.SecurityAgent",
    "com.apple.SecurityAgentHelper",
    "com.apple.UserNotificationCenter",
    "com.apple.notificationcenterui",
    "com.apple.dock",
    "com.apple.controlcenter",
    "com.apple.WindowServer",
    "com.apple.Spotlight",
    "com.apple.keychainaccess",
    "com.1password.1password",
    "com.1password.1password7",
    "com.bitwarden.desktop",
    "org.keepassxc.keepassxc",
)

# Payload/event keys that may carry user-visible text worth scanning/redacting.
_TEXT_FIELDS: tuple[str, ...] = (
    "text_content",
    "title",
    "command",
    "url",
    "text",
    "content",
    "window_title",
    "ocr_text",
    "query",
)


# --------------------------------------------------------------- redaction
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)

# OpenAI / Anthropic / Stripe / DeepSeek style keys (``sk-``, ``sk-ant-``,
# ``sk-proj-``, ``sk_live_`` ...).
_API_KEY_RE = re.compile(r"\bsk[_-](?:ant-|proj-)?[A-Za-z0-9_-]{16,}\b")

_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
)
_AWS_KEY_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_GOOGLE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")
_SLACK_TOKEN_RE = re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")

# Query-string secrets: keep the parameter name, hide the value.
_URL_SECRET_RE = re.compile(
    r"([?&](?:token|api_key|apikey|access_token|refresh_token|secret|client_secret"
    r"|password|password|passwd|auth)=)(?!\[REDACTED)([^&\s#]+)",
    re.IGNORECASE,
)

# Shell / .env assignments: ``PASSWORD=...``, ``OPENAI_API_KEY=...``.
_ENV_SECRET_RE = re.compile(
    r"(?<![?&\w])([A-Za-z0-9_]*(?:PASSWORD|PASSWD|SECRET|API_KEY|APIKEY|ACCESS_TOKEN"
    r"|AUTH_TOKEN|CLIENT_SECRET|PRIVATE_KEY|TOKEN))(\s*=\s*)"
    r"(?!\[REDACTED)(?:'[^']*'|\"[^\"]*\"|[^\s&'\"]+)",
    re.IGNORECASE,
)

# CLI flags: ``--password hunter2`` / ``--token=abc``.
_CLI_SECRET_RE = re.compile(
    r"(--(?:password|passwd|token|api-key|apikey|secret|auth-token|access-token"
    r"|client-secret)(?:=|\s+))(?!\[REDACTED)"
    r"(?:'[^']*'|\"[^\"]*\"|[^\s&'\"]+)",
    re.IGNORECASE,
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CN_MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")


def _as_tuple(value: Any) -> tuple[str, ...]:
    """Normalize a config value into a tuple of non-empty strings."""
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, Iterable):
        return ()
    items: list[str] = []
    for item in value:
        text = str(item).strip()
        if text:
            items.append(text)
    return tuple(items)


def _merge(base: tuple[str, ...], additions: Iterable[str]) -> tuple[str, ...]:
    """Case-insensitive stable union preserving first-seen order."""
    seen: set[str] = set()
    merged: list[str] = []
    for item in (*base, *additions):
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return tuple(merged)


@dataclass(frozen=True, slots=True)
class PrivacyConfig:
    """User-tunable privacy policy.

    ``from_dict`` merges user additions with the built-in defaults unless
    ``replace_defaults=True`` is passed, in which case the supplied lists are
    used verbatim.  A mapping may use either the dataclass field names or the
    shorthand ``exclude_*`` aliases.
    """

    excluded_apps: tuple[str, ...] = DEFAULT_EXCLUDED_APPS
    excluded_bundle_ids: tuple[str, ...] = DEFAULT_EXCLUDED_BUNDLE_IDS
    excluded_domains: tuple[str, ...] = ()
    excluded_keywords: tuple[str, ...] = ()
    redact_secrets: bool = True
    redact_pii: bool = False

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "PrivacyConfig":
        if not data:
            return cls()
        replace = bool(data.get("replace_defaults", False))

        apps = _as_tuple(data.get("excluded_apps", data.get("exclude_apps")))
        bundles = _as_tuple(
            data.get("excluded_bundle_ids", data.get("exclude_bundle_ids"))
        )
        domains = _as_tuple(
            data.get("excluded_domains", data.get("exclude_domains"))
        )
        keywords = _as_tuple(
            data.get("excluded_keywords", data.get("exclude_keywords"))
        )

        base_apps = () if replace else DEFAULT_EXCLUDED_APPS
        base_bundles = () if replace else DEFAULT_EXCLUDED_BUNDLE_IDS

        return cls(
            excluded_apps=_merge(base_apps, apps),
            excluded_bundle_ids=_merge(base_bundles, bundles),
            excluded_domains=_merge((), domains),
            excluded_keywords=_merge((), keywords),
            redact_secrets=bool(data.get("redact_secrets", True)),
            redact_pii=bool(data.get("redact_pii", False)),
        )


class PrivacyFilter:
    """Exclusion + redaction policy applied to raw events and spans."""

    def __init__(self, config: PrivacyConfig | None = None) -> None:
        self.config = config or PrivacyConfig()
        self._apps = {item.casefold() for item in self.config.excluded_apps}
        self._bundle_ids = {
            item.casefold() for item in self.config.excluded_bundle_ids
        }
        self._domains = tuple(
            self._normalize_domain(item) for item in self.config.excluded_domains
        )
        self._keywords = tuple(
            item.casefold() for item in self.config.excluded_keywords
        )
        self._secret_rules: list[tuple[re.Pattern[str], str]] = [
            (_PRIVATE_KEY_RE, "[REDACTED:PRIVATE_KEY]"),
            (_API_KEY_RE, "[REDACTED:API_KEY]"),
            (_GITHUB_TOKEN_RE, "[REDACTED:GITHUB_TOKEN]"),
            (_AWS_KEY_RE, "[REDACTED:AWS_KEY]"),
            (_GOOGLE_KEY_RE, "[REDACTED:GOOGLE_KEY]"),
            (_SLACK_TOKEN_RE, "[REDACTED:SLACK_TOKEN]"),
            (_BEARER_RE, "Bearer [REDACTED:TOKEN]"),
            (_JWT_RE, "[REDACTED:TOKEN]"),
            (_URL_SECRET_RE, r"\1[REDACTED:SECRET]"),
            (_ENV_SECRET_RE, r"\1\2[REDACTED:SECRET]"),
            (_CLI_SECRET_RE, r"\1[REDACTED:SECRET]"),
        ]

    # ----------------------------------------------------------- exclusion
    def should_exclude_event(self, event: Mapping[str, Any]) -> tuple[bool, str]:
        """Return ``(excluded, reason)`` for a raw event mapping."""
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            payload = {}

        app = str(event.get("app") or event.get("app_name") or "").strip()
        app_name = str(
            payload.get("app_name") or event.get("app_name") or ""
        ).strip()
        bundle_id = str(
            payload.get("bundle_id")
            or payload.get("bundle")
            or payload.get("bundleId")
            or ""
        ).strip()

        for candidate in (app_name, app):
            if candidate and candidate.casefold() in self._apps:
                return True, f"excluded_app:{candidate}"

        for candidate in (bundle_id, app):
            if candidate and candidate.casefold() in self._bundle_ids:
                return True, f"excluded_bundle_id:{candidate}"

        for domain in self._event_domains(event, payload):
            if self._domain_excluded(domain):
                return True, f"excluded_domain:{domain}"

        haystack = self._event_text(event, payload)
        if haystack and self._keywords:
            folded = haystack.casefold()
            for keyword in self._keywords:
                if keyword and keyword in folded:
                    return True, f"excluded_keyword:{keyword}"

        return False, ""

    def should_exclude_span(self, span: Mapping[str, Any]) -> bool:
        """Return ``True`` when a span belongs to an excluded application."""
        app = str(span.get("app") or "").strip()
        app_name = str(span.get("app_name") or span.get("app") or "").strip()
        payload = span.get("payload")
        bundle_id = ""
        if isinstance(payload, Mapping):
            bundle_id = str(
                payload.get("bundle_id") or payload.get("bundle") or ""
            ).strip()

        for candidate in (app_name, app):
            if candidate and candidate.casefold() in self._apps:
                return True
        for candidate in (bundle_id, app):
            if candidate and candidate.casefold() in self._bundle_ids:
                return True
        return False

    # ------------------------------------------------------------ redaction
    def redact_text(self, text: str) -> tuple[str, int]:
        """Redact secrets (and optionally PII) from *text*.

        Returns ``(redacted_text, redaction_count)``.  Non-string input is
        coerced with ``str`` so callers can pass payload values directly.
        """
        if text is None:
            return "", 0
        if not isinstance(text, str):
            text = str(text)
        if not text:
            return text, 0

        count = 0
        if self.config.redact_secrets:
            for pattern, replacement in self._secret_rules:
                text, replaced = pattern.subn(replacement, text)
                count += replaced

        if self.config.redact_pii:
            text, emails = _EMAIL_RE.subn("[REDACTED:PII]", text)
            text, mobiles = _CN_MOBILE_RE.subn("[REDACTED:PII]", text)
            count += emails + mobiles

        return text, count

    def sanitize_event(
        self, event: Mapping[str, Any]
    ) -> tuple[dict[str, Any] | None, dict[str, int]]:
        """Return a redacted shallow copy of *event*, or ``None`` if excluded.

        The second element is a stats mapping with the number of redactions
        applied (``{"redactions": n}``).  The original mapping is never mutated.
        """
        excluded, _reason = self.should_exclude_event(event)
        if excluded:
            return None, {"redactions": 0}

        redactions = 0
        sanitized = dict(event)

        text_content = sanitized.get("text_content")
        if isinstance(text_content, str) and text_content:
            text_content, count = self.redact_text(text_content)
            sanitized["text_content"] = text_content
            redactions += count

        payload = sanitized.get("payload")
        if isinstance(payload, Mapping):
            redacted_payload, count = self._redact_value(dict(payload))
            sanitized["payload"] = redacted_payload
            redactions += count

        return sanitized, {"redactions": redactions}

    # -------------------------------------------------------------- helpers
    def _redact_value(self, value: Any) -> tuple[Any, int]:
        """Recursively redact string leaves in a payload structure."""
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, Mapping):
            result: dict[Any, Any] = {}
            count = 0
            for key, item in value.items():
                redacted, sub = self._redact_value(item)
                result[key] = redacted
                count += sub
            return result, count
        if isinstance(value, list):
            items: list[Any] = []
            count = 0
            for item in value:
                redacted, sub = self._redact_value(item)
                items.append(redacted)
                count += sub
            return items, count
        if isinstance(value, tuple):
            items = []
            count = 0
            for item in value:
                redacted, sub = self._redact_value(item)
                items.append(redacted)
                count += sub
            return tuple(items), count
        return value, 0

    @staticmethod
    def _event_text(event: Mapping[str, Any], payload: Mapping[str, Any]) -> str:
        parts: list[str] = []
        for key in _TEXT_FIELDS:
            if key == "text_content":
                value = event.get("text_content")
            else:
                value = payload.get(key)
            if isinstance(value, str) and value:
                parts.append(value)
        for key in ("command", "title", "url"):
            value = event.get(key)
            if isinstance(value, str) and value:
                parts.append(value)
        return "\n".join(parts)

    @staticmethod
    def _event_domains(
        event: Mapping[str, Any], payload: Mapping[str, Any]
    ) -> list[str]:
        """Collect candidate domains from payload/url/context_key."""
        candidates: list[str] = []
        domain = payload.get("domain")
        if isinstance(domain, str) and domain.strip():
            candidates.append(domain.strip())

        url = payload.get("url")
        if isinstance(url, str) and url.strip():
            host = PrivacyFilter._hostname(url)
            if host:
                candidates.append(host)

        for key in ("context_key", "url"):
            value = event.get(key)
            if not isinstance(value, str):
                continue
            value = value.strip()
            if not value:
                continue
            if "://" in value:
                host = PrivacyFilter._hostname(value)
                if host:
                    candidates.append(host)
            elif "." in value and " " not in value and "/" not in value:
                candidates.append(value)
        return candidates

    @staticmethod
    def _hostname(url: str) -> str:
        try:
            return (urlsplit(url).hostname or "").strip().lower()
        except ValueError:
            return ""

    @staticmethod
    def _normalize_domain(domain: str) -> str:
        text = domain.strip().lower()
        if "://" in text:
            text = PrivacyFilter._hostname(text) or text
        if "/" in text:
            text = text.split("/", 1)[0]
        if ":" in text:
            text = text.split(":", 1)[0]
        return text.lstrip(".").removeprefix("www.")

    def _domain_excluded(self, domain: str) -> bool:
        normalized = self._normalize_domain(domain)
        if not normalized:
            return False
        for excluded in self._domains:
            if not excluded:
                continue
            if normalized == excluded or normalized.endswith("." + excluded):
                return True
        return False